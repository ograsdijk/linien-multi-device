from __future__ import annotations

import asyncio
import functools
import json
import logging
import math
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, List, Literal

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from linien_client.device import Device
from linien_common.influxdb import InfluxDBCredentials

from . import device_store, group_store
from .config import (
    get_api_host,
    get_api_port,
    get_plot_stream_default_fps,
    get_plot_stream_drop_old_frames,
    get_plot_stream_max_fps_cap,
)
from .device_config_store import (
    CONFIG_AUTO_LOCK_SCAN,
    CONFIG_AUTO_RELOCK,
    CONFIG_LOCK_ACCEPTANCE,
    CONFIG_LOCK_INDICATOR,
    DeviceConfigStore,
)
from . import board_diagnostics, stuck_capture
from . import raw_capture as raw_capture_module
from .board_event_store import (
    DEFAULT_MAX_PER_DEVICE as BOARD_EVENT_LIMIT,
    KIND_DIAGNOSIS,
    KIND_DISCONNECTED,
    KIND_JOURNAL_RESUMED,
    KIND_JOURNAL_STOPPED,
    KIND_PERSISTENT_LOG_ENABLED,
    KIND_RESET_CAUSE_CLEARED,
    KIND_REBOOT_REQUESTED,
    KIND_STUCK_CAPTURE_INSTALLED,
    KIND_STUCK_CAPTURE_REMOVED,
    KIND_STORAGE_RECOVERED,
    KIND_STORAGE_STALLED,
    KIND_STUCK_THREADS,
    KIND_TELEMETRY_OFFLINE,
    KIND_TELEMETRY_RECOVERED,
    BoardEventStore,
)
from .diagnosis import DiagnosisProbe
from .influx_writer import InfluxLineWriter
from .log_store import LogStore
from .manual_lock_postgres import (
    INCLUDE_GROUPS,
    LOCK_COMMAND_STATUSES,
    LOCK_SOURCES,
    VERIFICATION_STATUSES,
    LockResultPostgresService,
    RecordFilters,
)
from .path_utils import find_repo_root, resolve_repo_path
from .psd_store import PsdStore
from .rp_telemetry import RpTelemetryManager
from .schemas import (
    RestoreSettingsRequest,
    AutoLockCalibrateRequest,
    AutoLockCalibrationResult,
    AutoLockScanResult,
    AutoLockScanSettings,
    LockAcceptanceSettings,
    AutoRelockConfig,
    AutoRelockEnabledUpdate,
    AutoRelockState,
    DeviceIn,
    DeviceOut,
    DevicePatch,
    GroupIn,
    GroupOrderUpdate,
    GroupOut,
    GroupPatch,
    InfluxCredentials,
    LockIndicatorConfig,
    LoggingParamsUpdate,
    LoggingParamUpdate,
    LoggingStart,
    LogTailResponse,
    DeviceKeysIn,
    ParamUpdate,
    PostgresManualLockConfig,
    PostgresManualLockState,
    RangeSelection,
    SimultaneousAcquireIn,
    RawCaptureIn,
    SimultaneousStartPsd,
    SimultaneousSweepIn,
    StagedAutolockBeginRequest,
    StagedAutolockLockRequest,
    StagedAutolockRenewRequest,
    StagedAutolockStepRequest,
    StartPsdAcquisition,
    StopTask,
)
from .serializers import UNSERIALIZABLE, to_jsonable
from .session import DeviceSession, StagedAutolockError
from .session_registry import SessionRegistry
from .stream import WebsocketManager

manager = WebsocketManager(
    default_plot_fps=get_plot_stream_default_fps(),
    max_plot_fps_cap=get_plot_stream_max_fps_cap(),
    drop_old_plot_frames=get_plot_stream_drop_old_frames(),
)
lock_result_postgres = LockResultPostgresService()
log_store = LogStore(max_entries=10_000, max_age_s=24.0 * 60.0 * 60.0)
psd_store = PsdStore(max_entries=500, max_age_s=24.0 * 60.0 * 60.0)
device_config_store = DeviceConfigStore()
session_registry = SessionRegistry()
# Durable per-device timeline. Lives beside devices.json so a gateway
# restart -- which is itself often part of the incident -- does not erase
# the history of what the boards were doing.
board_event_store = BoardEventStore(
    resolve_repo_path("board_events.json", Path.cwd().resolve())
)
diagnosis_probe = DiagnosisProbe(session_registry, event_store=board_event_store)
logger = logging.getLogger(__name__)


def _publish_telemetry_status(device_key: str) -> None:
    """Push a fresh status frame after a telemetry state change.

    Only called when the telemetry cache actually moved (see
    RpTelemetryManager._material_signature), so a settled board does not
    generate a websocket message every poll.
    """
    session = session_registry.get(device_key)
    if session is None:
        return
    _publish_status_update(device_key, session)


def _fetch_influx_credentials(device_key: str):
    """Best-effort one-off credential lookup for the telemetry Influx write.

    Normally the credentials are cached when the operator opens or saves them
    in the UI. This covers the case where the gateway restarted since: it is
    rate-limited by the manager (INFLUX_CREDENTIAL_RETRY_S) and only runs for
    a connected device, so it is never part of the 30 s telemetry path.
    """
    session = session_registry.get(device_key)
    if session is None or not getattr(session, "connected", False):
        return None
    try:
        return session.logging_get_credentials()
    except Exception:  # noqa: BLE001 - credentials are optional here
        logger.debug(
            "Influx credential lookup failed for device=%s", device_key, exc_info=True
        )
        return None


# Every telemetry management action is long, blocking SSH work: an install is
# ~8 commands at up to SSH_COMMAND_TIMEOUT_S each plus the verify retries. They
# all share one bounded pool of their own, so no amount of telemetry work --
# a bulk install, or an operator clicking Install on a dozen boards in turn --
# can occupy the loop's default executor, which serves /api/devices/statuses,
# the PSD start/stop fan-outs, and every other asyncio.to_thread() caller.
TELEMETRY_SSH_CONCURRENCY = 4
_telemetry_ssh_executor: ThreadPoolExecutor | None = None
_telemetry_ssh_executor_lock = threading.Lock()


def _get_telemetry_ssh_executor() -> ThreadPoolExecutor:
    """The telemetry SSH pool, created on first use.

    Created lazily rather than at import so that a shutdown (which disposes of
    it) can be followed by another startup in the same process -- several
    TestClient instances in one test session do exactly that, and so does a
    uvicorn reload.
    """
    global _telemetry_ssh_executor
    with _telemetry_ssh_executor_lock:
        if _telemetry_ssh_executor is None:
            _telemetry_ssh_executor = ThreadPoolExecutor(
                max_workers=TELEMETRY_SSH_CONCURRENCY,
                thread_name_prefix="rp-telemetry-ssh",
            )
        return _telemetry_ssh_executor


async def _run_telemetry_ssh(action, *args):
    """Run one blocking telemetry SSH action off the loop's default executor."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_get_telemetry_ssh_executor(), action, *args)


# Diagnostics get their own pool rather than sharing the telemetry one: a
# fleet-wide collect is a dozen SSH sessions of up to a dozen commands each,
# and it must not leave an operator's Install or Start queued behind it.
DIAGNOSTICS_SSH_CONCURRENCY = 3
_diagnostics_ssh_executor: ThreadPoolExecutor | None = None
_diagnostics_ssh_executor_lock = threading.Lock()


def _get_diagnostics_ssh_executor() -> ThreadPoolExecutor:
    global _diagnostics_ssh_executor
    with _diagnostics_ssh_executor_lock:
        if _diagnostics_ssh_executor is None:
            _diagnostics_ssh_executor = ThreadPoolExecutor(
                max_workers=DIAGNOSTICS_SSH_CONCURRENCY,
                thread_name_prefix="board-diagnostics-ssh",
            )
        return _diagnostics_ssh_executor


async def _run_diagnostics_ssh(action, *args):
    """Run one blocking diagnostics SSH action off the loop's default executor."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_get_diagnostics_ssh_executor(), action, *args)


def _shutdown_diagnostics_ssh_executor() -> None:
    global _diagnostics_ssh_executor
    with _diagnostics_ssh_executor_lock:
        executor = _diagnostics_ssh_executor
        _diagnostics_ssh_executor = None
    if executor is not None:
        executor.shutdown(wait=False)


def _shutdown_telemetry_ssh_executor() -> None:
    global _telemetry_ssh_executor
    with _telemetry_ssh_executor_lock:
        executor = _telemetry_ssh_executor
        _telemetry_ssh_executor = None
    if executor is not None:
        executor.shutdown(wait=False)

influx_line_writer = InfluxLineWriter()
telemetry_manager = RpTelemetryManager(
    device_provider=device_store.list_devices,
    save_device=device_store.save_device,
    status_publisher=_publish_telemetry_status,
    log_callback=lambda **kwargs: _emit_log(**kwargs),
    credentials_fetcher=_fetch_influx_credentials,
    reload_device=device_store.get_device,
    influx_writer=influx_line_writer,
)


def _remove_rotating_file_handlers(logger_name: str) -> None:
    logger = logging.getLogger(logger_name)
    for handler in list(logger.handlers):
        if isinstance(handler, RotatingFileHandler):
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # noqa: BLE001 - best effort logger cleanup
                logging.getLogger(__name__).debug(
                    "Failed closing rotating handler for logger=%s",
                    logger_name,
                    exc_info=True,
                )


async def _startup() -> None:
    _remove_rotating_file_handlers("linien_client")
    _remove_rotating_file_handlers("linien_common")
    logging.getLogger("linien_client").setLevel(logging.WARNING)
    logging.getLogger("linien_common").setLevel(logging.WARNING)
    logging.getLogger("linien_client.deploy").setLevel(logging.WARNING)
    loop = asyncio.get_running_loop()
    manager.set_loop(loop)
    log_store.set_loop(loop)
    psd_store.set_loop(loop)
    if hasattr(lock_result_postgres, "set_event_callback"):
        lock_result_postgres.set_event_callback(
            lambda level, source, code, message, details: _emit_log(
                level=level,
                source=source,
                code=code,
                message=message,
                device_key=None,
                details=details,
            )
        )
    logging.getLogger("linien_client.device").setLevel(logging.WARNING)
    logging.getLogger("linien_client.device").propagate = False
    logging.getLogger("linien_client.connection").setLevel(logging.WARNING)
    logging.getLogger("linien_client.connection").propagate = False
    logging.getLogger(__name__).info(
        "UI dist=%s exists=%s assets_exists=%s",
        WEB_DIST_DIR,
        WEB_DIST_DIR.exists(),
        ASSETS_DIR.exists(),
    )
    if hasattr(lock_result_postgres, "start"):
        lock_result_postgres.start()
    diagnosis_probe.start()
    telemetry_manager.start()


async def _shutdown() -> None:
    if hasattr(lock_result_postgres, "stop"):
        lock_result_postgres.stop()
    diagnosis_probe.stop()
    await telemetry_manager.stop()
    _shutdown_telemetry_ssh_executor()
    _shutdown_diagnostics_ssh_executor()
    # Persist whatever the debounce was still holding, synchronously: the
    # process is about to go away, so a backgrounded write would not land.
    board_event_store.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await _startup()
    try:
        yield
    finally:
        await _shutdown()


app = FastAPI(title="Linien Gateway", lifespan=lifespan)

# allow_origins=["*"] together with allow_credentials=True is an invalid CORS
# combination (browsers reject it) and needlessly widens cross-site reach. This
# API uses no cookies/Authorization-credentialed requests, so credentials are
# not needed; keep the open origin for the trusted-LAN deployment but drop
# credentials. See the README "Security model" for the broader trust posture.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Compress HTTP responses (Content-Encoding: gzip) above 1 KB.
# Saves ~3.6x on the JS+CSS bundle initial page load (bench/bundle_gzip.mjs:
# 841 KB raw -> 235 KB gzipped). API JSON responses also benefit modestly.
# Does NOT touch WebSocket frames -- those use uvicorn's
# ws_per_message_deflate, configured separately in run.py / main().
app.add_middleware(GZipMiddleware, minimum_size=1024)


def _active_recovery_key(key: str) -> str | None:
    session = session_registry.get(key)
    recovery_active = getattr(session, "recovery_active", None)
    if callable(recovery_active) and recovery_active():
        return key
    return None


def _ensure_no_active_recovery(keys: list[str]) -> None:
    active_key = next(
        (key for key in keys if _active_recovery_key(key) is not None), None
    )
    if active_key is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Device recovery is running for {active_key}",
        )


@app.middleware("http")
async def reject_device_mutations_during_recovery(request, call_next):
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        parts = request.url.path.strip("/").split("/")
        if len(parts) >= 3 and parts[:2] == ["api", "devices"]:
            key = parts[2]
            suffix = "/".join(parts[3:])
            if suffix not in {
                "control/reboot",
                "control/auto_lock_candidates",
            }:
                try:
                    _ensure_no_active_recovery([key])
                except HTTPException as exc:
                    from fastapi.responses import JSONResponse

                    return JSONResponse(
                        status_code=exc.status_code,
                        content={"detail": exc.detail},
                    )
    return await call_next(request)


def _resolve_web_dist_dir() -> Path:
    repo_root = find_repo_root(Path(__file__))
    if repo_root is not None:
        return repo_root / "linien-web" / "dist"
    return Path(__file__).resolve().parents[2] / "linien-web" / "dist"


WEB_DIST_DIR = _resolve_web_dist_dir()
ASSETS_DIR = WEB_DIST_DIR / "assets"


def _ui_status_payload() -> dict:
    if ASSETS_DIR.exists():
        assets = sorted([item.name for item in ASSETS_DIR.iterdir() if item.is_file()])
    else:
        assets = []
    return {
        "dist_dir": str(WEB_DIST_DIR),
        "dist_exists": WEB_DIST_DIR.exists(),
        "index_exists": (WEB_DIST_DIR / "index.html").exists(),
        "assets_count": len(assets),
        "assets_sample": assets[:5],
    }


@app.get("/__ui/status")
def ui_status() -> dict:
    return _ui_status_payload()


@app.get("/api/ui/status")
def ui_status_api() -> dict:
    return _ui_status_payload()


def _emit_log(
    level: int,
    source: str,
    code: str,
    message: str,
    device_key: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    log_store.emit(
        level=level,
        source=source,
        code=code,
        message=message,
        device_key=device_key,
        details=details,
    )
    _record_board_event(code, message, device_key, details)


# Log codes that are also board history. Every one of these already fires
# exactly once per transition -- `_log_transitions` in rp_telemetry, the
# category-change guard in DeviceSession.apply_diagnosis -- so mirroring them
# costs nothing on the poll paths and cannot flood the timeline with repeats of
# a steady state.
_BOARD_EVENT_CODES: dict[str, str] = {
    "poll_failure": KIND_DISCONNECTED,
    "connection_diagnosis": KIND_DIAGNOSIS,
    "device_reboot_completed": KIND_REBOOT_REQUESTED,
    "rp_telemetry_unavailable": KIND_TELEMETRY_OFFLINE,
    "rp_telemetry_recovered": KIND_TELEMETRY_RECOVERED,
    "rp_storage_stalled": KIND_STORAGE_STALLED,
    "rp_storage_recovered": KIND_STORAGE_RECOVERED,
    "rp_stuck_threads": KIND_STUCK_THREADS,
    "rp_journal_stopped": KIND_JOURNAL_STOPPED,
    "rp_journal_resumed": KIND_JOURNAL_RESUMED,
}


def _record_board_event(
    code: str, message: str, device_key: str | None, details: dict[str, Any] | None
) -> None:
    kind = _BOARD_EVENT_CODES.get(code)
    if kind is None or not device_key:
        return
    board_event_store.record(device_key, kind, detail=message, data=details or {})
    if kind == KIND_REBOOT_REQUESTED:
        # This restart is already on the timeline. Drop the remembered boot id
        # so the next diagnosis probe does not notice the change and log it a
        # second time as a spontaneous reboot -- which would put the operator's
        # own reboot back into the instability count.
        board_event_store.forget_boot_id(device_key)


def _emit_psd(device_key: str, entry: dict[str, Any]) -> None:
    # `entry` already carries device_key (set in DeviceSession._build_psd_payload),
    # but normalize defensively so the stream is always keyed.
    if not entry.get("device_key"):
        entry = {**entry, "device_key": device_key}
    psd_store.emit(entry)


def _publish_config_update(device_key: str, config_name: str, value: dict) -> None:
    manager.publish(
        device_key,
        {
            "type": "config_update",
            "config_name": config_name,
            "value": value,
        },
    )


def _storable_config(config_name: str, normalized: dict) -> dict:
    """What is written to disk. The lock indicator's monitor_source is left out
    while it is the default, so gateways older than the chain B monitor source
    (whose schema forbids unknown keys) keep loading and saving the block."""
    if (
        config_name == CONFIG_LOCK_INDICATOR
        and normalized.get("monitor_source", "monitor") == "monitor"
    ):
        normalized = {k: v for k, v in normalized.items() if k != "monitor_source"}
    return normalized


def _persist_config_block(device: Device, config_name: str, value: dict) -> None:
    normalized = _storable_config(config_name, _normalize_config_payload(config_name, value))
    parameters = device.parameters if isinstance(device.parameters, dict) else {}
    parameters[config_name] = normalized
    device.parameters = parameters
    device_store.save_device(device)
    device_config_store.set_config(device.key, config_name, normalized)


def _persist_influx_logging_state(device: Device, value: dict) -> None:
    interval_s = value.get("interval_s")
    interval_numeric: float | None
    try:
        interval_numeric = float(interval_s)
    except (TypeError, ValueError):
        interval_numeric = None
    if interval_numeric is not None and not math.isfinite(interval_numeric):
        interval_numeric = None

    params: list[str] = []
    seen: set[str] = set()
    raw_params = value.get("params")
    if isinstance(raw_params, (list, tuple, set)):
        for item in raw_params:
            if not isinstance(item, str):
                continue
            name = item.strip()
            if not name or name in seen:
                continue
            seen.add(name)
            params.append(name)

    state_payload: dict[str, Any] = {
        "enabled": bool(value.get("enabled", False)),
    }
    if interval_numeric is not None and interval_numeric > 0:
        state_payload["interval_s"] = max(0.1, interval_numeric)
    if bool(value.get("params_configured", False)):
        state_payload["params"] = params

    parameters = device.parameters if isinstance(device.parameters, dict) else {}
    parameters["influx_logging_state"] = state_payload
    device.parameters = parameters
    device_store.save_device(device)


def _group_out(group: group_store.Group) -> GroupOut:
    return GroupOut(
        key=group.key,
        name=group.name,
        device_keys=group.device_keys,
        auto_include=group.auto_include,
    )


def _publish_status_update(device_key: str, session: DeviceSession) -> None:
    manager.publish(
        device_key,
        {
            "type": "status",
            **session.status(),
        },
    )


def _seed_config_store_from_device(device: Device) -> None:
    parameters = device.parameters if isinstance(device.parameters, dict) else {}
    if not parameters:
        return
    existing = device_config_store.get_device_configs(device.key)
    for config_name in (
        CONFIG_AUTO_LOCK_SCAN,
        CONFIG_LOCK_INDICATOR,
        CONFIG_AUTO_RELOCK,
        CONFIG_LOCK_ACCEPTANCE,
    ):
        if config_name in existing:
            continue
        raw = parameters.get(config_name)
        if isinstance(raw, dict):
            try:
                normalized = _normalize_config_payload(config_name, raw)
            except HTTPException:
                logger.warning(
                    "Skipping invalid persisted config block device=%s config=%s",
                    device.key,
                    config_name,
                )
                continue
            device_config_store.set_config(
                device.key, config_name, _storable_config(config_name, normalized)
            )


def _normalize_config_payload(config_name: str, value: dict) -> dict:
    if config_name == CONFIG_LOCK_INDICATOR:
        return LockIndicatorConfig.model_validate(value).model_dump()
    if config_name == CONFIG_AUTO_LOCK_SCAN:
        return AutoLockScanSettings.model_validate(value).model_dump()
    if config_name == CONFIG_AUTO_RELOCK:
        return AutoRelockConfig.model_validate(value).model_dump()
    if config_name == CONFIG_LOCK_ACCEPTANCE:
        return LockAcceptanceSettings.model_validate(value).model_dump()
    raise HTTPException(status_code=422, detail=f"Unknown config name: {config_name}")


def _get_device_or_404(key: str) -> Device:
    device = device_store.get_device(key)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found")
    return device


def _run_session_action(action) -> dict:
    try:
        action()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True}


def _session_for_device(device: Device) -> DeviceSession:
    _seed_config_store_from_device(device)
    if device_config_store.apply_configs_to_device(device):
        device_store.save_device(device)
    with session_registry.lock_for(device.key):
        session = session_registry.get_or_create(
            device.key,
            lambda: DeviceSession(
                device,
                manager,
                lock_result_postgres,
                log_event_callback=_emit_log,
                diagnosis_request_callback=diagnosis_probe.request,
            ),
        )
        session.device = device
        session.set_log_event_callback(_emit_log)
        session.set_psd_event_callback(_emit_psd)
        session.set_diagnosis_request_callback(diagnosis_probe.request)
        session.set_telemetry_provider(telemetry_manager.status_fields)
        session.sync_configs_from_device()
        return session


def _get_session(key: str) -> DeviceSession:
    device = _get_device_or_404(key)
    return _session_for_device(device)


@app.get("/api/devices", response_model=List[DeviceOut])
def list_devices() -> List[DeviceOut]:
    devices = device_store.list_devices()
    return [DeviceOut(**device.__dict__) for device in devices]


@app.post("/api/devices", response_model=DeviceOut)
def create_device(payload: DeviceIn) -> DeviceOut:
    data = payload.model_dump()
    if data.get("key") is None:
        data.pop("key", None)
    device = Device(**data)
    if device_store.get_device(device.key) is not None:
        raise HTTPException(status_code=409, detail="Device key already exists")
    device_store.save_device(device)
    group_store.add_device_to_auto_groups(device.key)
    return DeviceOut(**device.__dict__)


@app.patch("/api/devices/{key}", response_model=DeviceOut)
def update_device(key: str, payload: DevicePatch) -> DeviceOut:
    device = _get_device_or_404(key)
    with session_registry.lock_for(key):
        session = _session_for_device(device)
        if session.recovery_active():
            raise HTTPException(status_code=409, detail="Device recovery is running")
        data = payload.model_dump(exclude_unset=True)
        for field, value in data.items():
            setattr(device, field, value)
        device_store.save_device(device)
        session.device = device
    return DeviceOut(**device.__dict__)


@app.delete("/api/devices/{key}")
def delete_device(key: str) -> dict:
    device = _get_device_or_404(key)
    existing = session_registry.get(key)
    if existing is not None:
        # Outside the key lock: a relock action takes seconds, and every other
        # request for this device would queue behind it.
        existing.await_relock_action()
    with session_registry.lock_for(key):
        session = session_registry.remove(key)
        if session is not None:
            session.cancel_recovery(removed=True, wait=True)
            session.disconnect()
    device_store.remove_device(device)
    device_config_store.remove_device(key)
    group_store.remove_device_from_groups(key)
    telemetry_manager.forget(key)
    board_event_store.forget(key)
    return {"ok": True}


@app.get("/api/groups", response_model=List[GroupOut])
def list_groups() -> List[GroupOut]:
    devices = device_store.list_devices()
    groups = group_store.list_groups([device.key for device in devices])
    return [_group_out(group) for group in groups]


@app.post("/api/groups", response_model=GroupOut)
def create_group(payload: GroupIn) -> GroupOut:
    devices = device_store.list_devices()
    valid_keys = {device.key for device in devices}
    device_keys = [key for key in payload.device_keys if key in valid_keys]
    group = group_store.create_group(
        payload.name, device_keys, auto_include=payload.auto_include
    )
    return _group_out(group)


@app.put("/api/groups/order", response_model=List[GroupOut])
def reorder_groups(payload: GroupOrderUpdate) -> List[GroupOut]:
    groups = group_store.reorder_groups(payload.keys)
    return [_group_out(group) for group in groups]


@app.patch("/api/groups/{key}", response_model=GroupOut)
def update_group(key: str, payload: GroupPatch) -> GroupOut:
    devices = device_store.list_devices()
    valid_keys = {device.key for device in devices}
    data = payload.model_dump(exclude_unset=True)
    device_keys = data.get("device_keys")
    if device_keys is not None:
        data["device_keys"] = [item for item in device_keys if item in valid_keys]
    try:
        group = group_store.update_group(key, **data)
    except KeyError:
        raise HTTPException(status_code=404, detail="Group not found")
    return _group_out(group)


@app.delete("/api/groups/{key}")
def delete_group(key: str) -> dict:
    group_store.delete_group(key)
    return {"ok": True}


@app.post("/api/devices/{key}/connect")
def connect_device(key: str) -> dict:
    session = _get_session(key)
    with session_registry.lock_for(key):
        try:
            session.connect_async()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True}


@app.post("/api/devices/{key}/disconnect")
def disconnect_device(key: str) -> dict:
    session = _get_session(key)
    session.await_relock_action()
    with session_registry.lock_for(key):
        try:
            session.disconnect()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True}


@app.get("/api/devices/{key}/status")
def device_status(key: str) -> dict:
    # Validate the key before lock_for() so requests for unknown keys can't
    # allocate per-key locks that are never freed (unbounded growth). (#53)
    _get_device_or_404(key)
    with session_registry.lock_for(key):
        session = _get_session(key)
        return session.status()


@app.get("/api/devices/statuses")
async def device_statuses() -> dict[str, dict]:
    devices = device_store.list_devices()

    def _status_for(device: Device) -> tuple[str, dict]:
        with session_registry.lock_for(device.key):
            session = _session_for_device(device)
            return device.key, session.status()

    results = await asyncio.gather(
        *(asyncio.to_thread(_status_for, device) for device in devices),
        return_exceptions=True,
    )
    payload: dict[str, dict] = {}
    for item in results:
        if isinstance(item, Exception):
            logger.warning(
                "device_statuses worker failed: %s", item, exc_info=item
            )
            continue
        key, status = item
        payload[key] = status
    return payload


@app.get("/api/devices/{key}/params")
def device_params(key: str) -> list:
    # Validate before lock_for() (see device_status). (#53)
    _get_device_or_404(key)
    with session_registry.lock_for(key):
        session = _get_session(key)
        return session.param_metadata()


@app.patch("/api/devices/{key}/params/{name}")
def set_parameter(key: str, name: str, payload: ParamUpdate) -> dict:
    session = _get_session(key)
    try:
        session.set_param(name, payload.value, payload.write_registers)
    except AttributeError:
        raise HTTPException(status_code=404, detail="Parameter not found")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True}


@app.post("/api/devices/{key}/control/write_registers")
def write_registers(key: str) -> dict:
    session = _get_session(key)
    return _run_session_action(session.write_registers)


@app.post("/api/devices/{key}/control/start_server")
def start_server(key: str) -> dict:
    session = _get_session(key)
    with session_registry.lock_for(key):
        try:
            session.start_server()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True}


@app.post("/api/devices/{key}/control/reboot", status_code=202)
def reboot_device(key: str, response: Response) -> dict:
    session = _get_session(key)
    with session_registry.lock_for(key):
        try:
            recovery = session.start_reboot()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    # From here on the board may restart, so the remembered boot id is no
    # longer a baseline for "did this board restart on its own". Cleared on
    # *dispatch* rather than on completion: the reboot can time out or be
    # cancelled after the command has already landed, and in those paths no
    # `device_reboot_completed` is ever emitted -- so a later probe would see
    # the changed id and file a spontaneous `reboot_detected`, putting the
    # operator's own reboot into the instability count.
    board_event_store.forget_boot_id(key)
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True, "operation_id": recovery["operation_id"]}


LOCK_ACQUISITION_ID_HEADER = "X-Lock-Acquisition-Id"


def _lock_attempt_http_error(
    status_code: int, detail: Any, exc: BaseException
) -> HTTPException:
    """An HTTPException that also identifies the failed lock attempt, if any.

    A dict ``detail`` gains a ``lock_acquisition_id`` key. A string ``detail``
    stays a string -- clients parse it -- and the ID goes in the
    ``X-Lock-Acquisition-Id`` header instead. An attempt refused by a precheck
    (not connected, already locked, actuator busy) never started, so it has no
    ID and gets neither.
    """
    acquisition_id = getattr(exc, "lock_acquisition_id", None)
    if not isinstance(acquisition_id, str):
        return HTTPException(status_code=status_code, detail=detail)
    if isinstance(detail, dict):
        return HTTPException(
            status_code=status_code,
            detail={**detail, "lock_acquisition_id": acquisition_id},
            headers={LOCK_ACQUISITION_ID_HEADER: acquisition_id},
        )
    return HTTPException(
        status_code=status_code,
        detail=detail,
        headers={LOCK_ACQUISITION_ID_HEADER: acquisition_id},
    )


@app.post("/api/devices/{key}/control/start_lock")
def start_lock(key: str) -> dict:
    """Start a manual lock.

    Returns ``{"ok": true, "lock_acquisition_id": "<uuid>"}``; the session
    records the attempt (trace copied before the lock command) under that ID.
    """
    session = _get_session(key)
    try:
        acquisition_id = session.start_lock()
    except ValueError as exc:
        _emit_log(
            level=logging.ERROR,
            source="lock",
            code="manual_lock_failed",
            message="Manual lock failed.",
            device_key=key,
            details={
                "error": str(exc),
                "lock_acquisition_id": getattr(exc, "lock_acquisition_id", None),
            },
        )
        raise _lock_attempt_http_error(422, str(exc), exc)
    except RuntimeError as exc:
        _emit_log(
            level=logging.ERROR,
            source="lock",
            code="manual_lock_failed",
            message="Manual lock failed.",
            device_key=key,
            details={
                "error": str(exc),
                "lock_acquisition_id": getattr(exc, "lock_acquisition_id", None),
            },
        )
        raise _lock_attempt_http_error(409, str(exc), exc)
    response: dict[str, Any] = {"ok": True}
    if isinstance(acquisition_id, str):
        response["lock_acquisition_id"] = acquisition_id
    _emit_log(
        level=logging.INFO,
        source="lock",
        code="manual_lock_attempt",
        message="Manual lock command accepted.",
        device_key=key,
        details={"lock_acquisition_id": response.get("lock_acquisition_id")},
    )
    return response


@app.get("/api/devices/{key}/lock-indicator")
def get_lock_indicator_config(key: str) -> dict:
    session = _get_session(key)
    return session.get_lock_indicator_config()


@app.put("/api/devices/{key}/lock-indicator")
def update_lock_indicator_config(key: str, payload: LockIndicatorConfig) -> dict:
    device = _get_device_or_404(key)
    session = _session_for_device(device)
    saved_config = session.update_lock_indicator_config(payload.model_dump())
    _persist_config_block(device, CONFIG_LOCK_INDICATOR, saved_config)
    _publish_config_update(device.key, CONFIG_LOCK_INDICATOR, saved_config)
    return saved_config


@app.post("/api/devices/{key}/control/start_sweep")
def start_sweep(key: str) -> dict:
    session = _get_session(key)
    return _run_session_action(session.start_sweep)


def _prepare_sweep(
    session: DeviceSession, sweep_speed: int | None, restart_from_center: bool
) -> None:
    """Per-device setup before the synchronized trigger (timing not critical)."""
    if sweep_speed is not None:
        session.set_param("sweep_speed", int(sweep_speed), write_registers=False)
    session.start_sweep()  # lock off, combined_offset=0, write_registers (loads speed)
    if restart_from_center:
        # Park the ramp at center, ready for the synchronized run=1 in phase 2.
        session.set_csr_direct("logic_sweep_run", 0)


@app.post("/api/control/start_sweep")
async def start_sweep_simultaneous(body: SimultaneousSweepIn) -> dict:
    """Trigger a sweep on an explicit set of devices at roughly the same time.

    Connected devices are prepared individually (load sweep_speed, unlock, flush
    registers, park at center), then a single tiny CSR write per device is fired
    concurrently so the ramps restart from center together. Unconnected device
    keys are skipped and reported. See the plan/docs: this delivers a roughly
    simultaneous start with an aligned starting phase, not sub-ms phase-lock.
    """
    _ensure_no_active_recovery(body.device_keys)
    pairs = [(key, session_registry.get(key)) for key in body.device_keys]
    connected = [
        (key, session)
        for key, session in pairs
        if session is not None and session.control is not None
    ]
    skipped = [
        key
        for key, session in pairs
        if session is None or session.control is None
    ]

    # Phase 1 — per-device setup (order/timing not critical).
    try:
        for _key, session in connected:
            await asyncio.to_thread(
                _prepare_sweep, session, body.sweep_speed, body.restart_from_center
            )

        # Phase 2 — synchronized trigger: one queued CSR write per device, fired
        # concurrently to minimize dispatch skew.
        if body.restart_from_center and connected:
            await asyncio.gather(
                *(
                    asyncio.to_thread(session.set_csr_direct, "logic_sweep_run", 1)
                    for _key, session in connected
                )
            )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    return {
        "started": [key for key, _session in connected],
        "skipped_unconnected": skipped,
        "sweep_speed": body.sweep_speed,
    }


async def _trigger_and_acquire(
    connected: list[tuple[str, DeviceSession]],
    timeout_s: float | None,
    skip_frames: int = 1,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Stop, synchronously restart, then capture one trace per device.

    Phase 1 parks every device's sweep at center (the "stop"). Phase 2 fires a
    synchronized ``logic_sweep_run`` 0->1 edge across all of them (the "start at
    roughly the same time"). Phase 3 captures each device's next complete sweep
    frame, after discarding ``skip_frames`` fresh frames (see
    ``wait_for_fresh_trace``). Devices keep sweeping afterward. Per-device
    failures land in ``skipped`` rather than failing the whole batch.
    """
    traces: dict[str, Any] = {}
    skipped: dict[str, str] = {}
    if not connected:
        return traces, skipped

    # Phase 1 -- stop: prepare + park each at center (run=0). Reuses the same
    # per-device setup as the simultaneous-sweep endpoint.
    prepared: list[tuple[str, DeviceSession]] = []
    for key, session in connected:
        try:
            await asyncio.to_thread(_prepare_sweep, session, None, True)
            prepared.append((key, session))
        except (ValueError, RuntimeError) as exc:
            skipped[key] = str(exc)

    # Phase 2 -- start together: synchronized run 0->1 across all devices.
    await asyncio.gather(
        *(
            asyncio.to_thread(session.set_csr_direct, "logic_sweep_run", 1)
            for _key, session in prepared
        ),
        return_exceptions=True,
    )

    # Phase 3 -- capture each device's next complete sweep frame.
    async def _capture(key: str, session: DeviceSession):
        try:
            return key, await asyncio.to_thread(
                session.wait_for_fresh_trace, timeout_s, skip_frames
            )
        except (ValueError, RuntimeError) as exc:
            return key, exc

    for key, outcome in await asyncio.gather(
        *(_capture(key, session) for key, session in prepared)
    ):
        if isinstance(outcome, Exception):
            skipped[key] = str(outcome)
        else:
            traces[key] = outcome
    return traces, skipped


@app.post("/api/devices/{key}/control/acquire_scan")
async def acquire_scan(key: str) -> dict:
    """Trigger one sweep on a single device and return that scan's trace.

    Stops the sweep, restarts it from center, then returns the next complete
    frame. The device keeps sweeping afterward.
    """
    session = _get_session(key)
    traces, skipped = await _trigger_and_acquire([(key, session)], None)
    if key in traces:
        return traces[key]
    raise HTTPException(
        status_code=409, detail=skipped.get(key, "Failed to acquire trace")
    )


@app.post("/api/control/acquire_scan")
async def acquire_scan_simultaneous(body: SimultaneousAcquireIn) -> dict:
    """Trigger a synchronized sweep on a set of devices and return each trace.

    All selected devices are stopped, then restarted from center at roughly the
    same time, then each device's next complete sweep frame is captured. This
    yields phase-aligned single-scan traces. Unconnected or timed-out devices
    are reported under `skipped` instead of failing the whole batch.
    """
    _ensure_no_active_recovery(body.device_keys)
    pairs = [(key, session_registry.get(key)) for key in body.device_keys]
    connected = [
        (key, session)
        for key, session in pairs
        if session is not None and session.control is not None
    ]
    skipped: dict[str, str] = {
        key: "unconnected"
        for key, session in pairs
        if session is None or session.control is None
    }

    traces, capture_skipped = await _trigger_and_acquire(connected, body.timeout_s)
    skipped.update(capture_skipped)
    return {"traces": traces, "skipped": skipped}


@app.post("/api/devices/{key}/control/start_autolock")
def start_autolock(key: str, payload: RangeSelection) -> dict:
    session = _get_session(key)
    return _run_session_action(lambda: session.start_autolock(payload.x0, payload.x1))


@app.post("/api/devices/{key}/control/auto_lock_candidates")
async def auto_lock_candidates(
    key: str,
    payload: AutoLockScanSettings | None = None,
    acquire: bool = False,
    timeout_s: float | None = None,
    detector: Literal["strict", "coarse", "auto"] = "strict",
    include_coarse: bool = False,
    coarse_min_relative_score: float | None = Query(default=None, gt=0.0, le=1.0),
    coarse_max_candidates: int | None = Query(default=None, ge=1, le=64),
    skip_frames: int = Query(default=1, ge=1, le=4),
    include_trace: bool = False,
) -> dict:
    """Detect lockable target(s) on the current scan WITHOUT locking.

    Returns {"found", "candidate", "candidates", "reason", "frame"}: `candidates` is
    every accepted crossing (desc score, see find_auto_lock_candidates), `candidate` is
    the best-score one, and `frame` reports the identity/geometry of the analysed frame
    (frame_id, acquired_at, sweep center/amplitude, n_points, modulation_frequency_hz,
    sideband_spacing_samples, noise_floor).
    `hysteresis_settings` {h_per_volt, tolerance_per_volt, floor_v,
    max_extra_tolerance_v} is the device's effective auto-lock hysteresis model (the
    active staged run's settings, else stored settings merged with the request body),
    so a caller can predict `-h_per_volt * dL` for a geometry change made outside a
    staged run. Read-only; the staged `hysteresis` block is unchanged.

    With no body, uses the device's stored auto-lock-scan settings. With `acquire=true`,
    atomically triggers a NEW frame (the same restart-and-capture mechanism as
    `acquire_scan`) and detects on exactly that frame; with the default `acquire=false`
    it detects on the latest cached frame. `timeout_s` only applies to `acquire=true`.
    `detector` picks the detection when no staged run owns it: `strict` (default),
    `coarse`, or `auto` (strict falling back to coarse, as a staged run does); the
    response's `detector` says which one produced `candidates`.
    `include_coarse=true` adds read-only `coarse_candidates` + `coarse_frame` (the
    coarse detector's plausible candidates) when `candidates` came from the strict
    detector -- for serrodyne order identification only: never stored in a staged
    run, never valid for `target_index`/lockability. `coarse_min_relative_score` /
    `coarse_max_candidates` override the coarse detector's cut-offs for that block.
    `skip_frames` (acquire=true only) discards that many fresh frames after the
    sweep restart before capturing; a caller that just changed something the
    trace depends on (e.g. NLTL power) passes 2 so a frame already in flight
    when the request arrived can never be the one analysed.
    `include_trace=true` adds `trace` -- the combined-error trace (volts) of
    exactly the analysed frame, with its frame_id and sweep geometry -- so a
    caller measuring on the raw trace uses the same frame as the detection.
    Lets an orchestrator probe for an error signal (e.g. while stepping the NLTL offset)
    before committing to a lock via auto_lock_scan. Read-only: never locks, never moves
    the sweep center/amplitude (beyond the sweep restart `acquire=true` already does
    to capture a fresh frame), never persists settings.
    """
    device = _get_device_or_404(key)
    session = _session_for_device(device)
    settings_payload = (
        payload.model_dump(exclude_unset=True) if payload is not None else None
    )
    min_frame_id: int | None = None
    if acquire:
        # Refuse a locked device BEFORE triggering a sweep restart: the
        # restart-and-capture mechanism switches the lock OFF via
        # start_sweep(), which must never happen as a side effect of what is
        # documented as a read-only, never-locks endpoint (fix #1). An active
        # staged run does NOT refuse this call -- the orchestrator probing
        # with acquire=true while a run is active is explicitly allowed.
        try:
            await asyncio.to_thread(session.auto_lock_candidates_acquire_precheck)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        traces, skipped = await _trigger_and_acquire(
            [(key, session)], timeout_s, skip_frames
        )
        if key not in traces:
            raise HTTPException(
                status_code=409, detail=skipped.get(key, "Failed to acquire trace")
            )
        min_frame_id = traces[key].get("frame_id")
    try:
        # Detection reads sweep params over rpyc and runs the detector: keep it off
        # the event loop, as every other session call from an async route does.
        result = await asyncio.to_thread(
            functools.partial(
                session.auto_lock_candidates_detect,
                settings_payload,
                detector,
                include_coarse=include_coarse,
                coarse_min_relative_score=coarse_min_relative_score,
                coarse_max_candidates=coarse_max_candidates,
            )
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    # The sweep keeps running, so the analysed frame may be a newer one than the
    # acquired frame -- still after the trigger and at the same geometry. It must
    # never be an OLDER one; `frame` always reports the frame actually analysed.
    analysed_id = (result.get("frame") or {}).get("frame_id")
    if (
        min_frame_id is not None
        and analysed_id is not None
        and int(analysed_id) < int(min_frame_id)
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Analysed frame {analysed_id} predates the acquired frame {min_frame_id}."
            ),
        )
    # A read-only call made while a staged auto-lock run is active still has
    # to advance what the run considers its latest frame (spec C2), so a
    # later `step`/`lock` can reference it by frame_id without the caller
    # having to drive another `step`. No-op if no run is active or this
    # frame doesn't fit the run (see staged_autolock_observe_frame).
    frame = result.get("frame")
    candidates = result.get("candidates")
    if frame is not None and candidates is not None:
        await asyncio.to_thread(
            session.staged_autolock_observe_frame, frame, candidates
        )
    if include_trace:
        result["trace"] = await _analysed_frame_trace(session, frame)
    return result


async def _analysed_frame_trace(session: DeviceSession, frame: dict | None) -> dict:
    """The combined-error trace of exactly the frame a detection analysed; 409
    if it is unknown or has already aged out of the per-frame buffer."""
    frame_id = (frame or {}).get("frame_id")
    if frame_id is None:
        raise HTTPException(status_code=409, detail="Analysed frame has no frame_id.")
    trace = await asyncio.to_thread(session.unlocked_trace_for_frame, int(frame_id))
    if trace is None:
        raise HTTPException(
            status_code=409,
            detail=f"Trace of analysed frame {frame_id} is no longer cached.",
        )
    return {
        "frame_id": int(frame_id),
        "sweep_center": frame.get("sweep_center_v"),
        "sweep_amplitude": frame.get("sweep_amplitude_v"),
        "n_points": len(trace),
        "combined_error": trace,
    }


def _auto_lock_event_details(result: dict[str, Any]) -> dict[str, Any]:
    """Board-event payload for a started auto-lock.

    Puts the detection the lock was started from on the per-device record
    rather than only in the HTTP response.
    """
    details: dict[str, Any] = {
        "target_voltage": result.get("target_voltage"),
        "target_index": result.get("target_index"),
        "score": result.get("score"),
        "lock_acquisition_id": result.get("lock_acquisition_id"),
    }
    handover_timing = result.get("handover_command_timing")
    if isinstance(handover_timing, dict):
        details["handover_command_timing"] = handover_timing
    refinement = result.get("refinement")
    if isinstance(refinement, dict):
        details.update({
            "refinement_trigger": refinement.get("trigger"),
            "refinement_stages": len(refinement.get("stages") or []),
            "refinement_initial_resolution_samples": refinement.get("initial_resolution_samples"),
            "refinement_final_center_v": refinement.get("final_center_v"),
            "refinement_final_amplitude_v": refinement.get("final_amplitude_v"),
        })
        stages = refinement.get("stages")
        final_verification = next(
            (stage for stage in reversed(stages or [])
             if isinstance(stage, dict) and stage.get("kind") == "final_verify"),
            None,
        )
        if isinstance(final_verification, dict):
            keys = (
                "acceptance_policy", "acceptance_passed",
                "first_target_voltage_v", "second_target_voltage_v",
                "signed_drift_v", "drift_rate_v_s", "observation_interval_s",
                "capture_tolerance_v", "time_since_last_geometry_change_s",
                "geometry_change_timestamp_source", "configured_handover_s",
                "handover_duration_source",
            )
            details["final_verification"] = {
                key: final_verification[key] for key in keys
                if key in final_verification
            }
    return details


@app.post(
    "/api/devices/{key}/control/auto_lock_scan",
    response_model=AutoLockScanResult,
)
def auto_lock_scan(key: str, payload: AutoLockScanSettings) -> dict:
    device = _get_device_or_404(key)
    session = _session_for_device(device)
    settings_payload = session.update_auto_lock_scan_settings(
        payload.model_dump(exclude_unset=True)
    )
    _persist_config_block(device, CONFIG_AUTO_LOCK_SCAN, settings_payload)
    _publish_config_update(device.key, CONFIG_AUTO_LOCK_SCAN, settings_payload)
    _emit_log(
        level=logging.INFO,
        source="auto_lock_scan",
        code="auto_lock_scan_attempt",
        message="Auto-lock from scan requested.",
        device_key=key,
    )
    try:
        result = session.auto_lock_from_scan(settings_payload)
    except (RuntimeError, ValueError) as exc:
        # The session has already recorded the attempt (if it got past its
        # prechecks); the API only reports it.
        status_code = 409 if isinstance(exc, RuntimeError) else 422
        details: dict[str, Any] = {
            "error": str(exc),
            "lock_acquisition_id": getattr(exc, "lock_acquisition_id", None),
        }
        refinement = getattr(exc, "refinement", None)
        if isinstance(refinement, dict):
            details["refinement"] = refinement
        _emit_log(
            level=logging.ERROR,
            source="auto_lock_scan",
            code="auto_lock_scan_failed",
            message="Auto-lock from scan failed.",
            device_key=key,
            details=details,
        )
        if isinstance(refinement, dict):
            raise _lock_attempt_http_error(
                status_code, {"message": str(exc), "refinement": refinement}, exc
            )
        raise _lock_attempt_http_error(status_code, str(exc), exc)
    _emit_log(
        level=logging.INFO,
        source="auto_lock_scan",
        code="auto_lock_scan_started",
        message="Auto-lock from scan started.",
        device_key=key,
        details=_auto_lock_event_details(result),
    )
    return result


@app.post(
    "/api/devices/{key}/control/auto_lock_scan/calibrate",
    response_model=AutoLockCalibrationResult,
)
def calibrate_auto_lock_scan(key: str, payload: AutoLockCalibrateRequest) -> dict:
    device = _get_device_or_404(key)
    session = _session_for_device(device)
    try:
        calibration = session.calibrate_auto_lock_settings(
            include_monitor=payload.include_monitor,
            allow_single_side=payload.allow_single_side,
        )
    except RuntimeError as exc:
        _emit_log(
            level=logging.ERROR,
            source="auto_lock_scan",
            code="auto_lock_calibrate_failed",
            message="Auto-lock calibration failed.",
            device_key=key,
            details={"error": str(exc)},
        )
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        _emit_log(
            level=logging.ERROR,
            source="auto_lock_scan",
            code="auto_lock_calibrate_failed",
            message="Auto-lock calibration failed.",
            device_key=key,
            details={"error": str(exc)},
        )
        raise HTTPException(status_code=422, detail=str(exc))

    settings_payload = session.update_auto_lock_scan_settings(
        calibration.settings.__dict__.copy()
    )
    _persist_config_block(device, CONFIG_AUTO_LOCK_SCAN, settings_payload)
    _publish_config_update(device.key, CONFIG_AUTO_LOCK_SCAN, settings_payload)
    _emit_log(
        level=logging.INFO,
        source="auto_lock_scan",
        code="auto_lock_calibrated",
        message="Auto-lock settings calibrated from trace.",
        device_key=key,
        details={
            "amplitude": calibration.amplitude,
            "feature_half_width_v": calibration.feature_half_width_v,
            "target_voltage": calibration.target_voltage,
            "hz_per_v": calibration.hz_per_v,
            "include_monitor": payload.include_monitor,
            "allow_single_side": payload.allow_single_side,
        },
    )
    return {
        "settings": settings_payload,
        "amplitude": calibration.amplitude,
        "feature_half_width_v": calibration.feature_half_width_v,
        "target_index": calibration.target_index,
        "target_voltage": calibration.target_voltage,
        "target_slope_rising": calibration.target_slope_rising,
        "symmetry": calibration.symmetry,
        "monitor_level": calibration.monitor_level,
        "hz_per_v": calibration.hz_per_v,
        "detail": calibration.detail,
    }


def _staged_autolock_http_error(exc: StagedAutolockError) -> HTTPException:
    detail: Any = str(exc)
    if exc.details:
        # e.g. a hysteresis-window refusal, with the window it applied.
        detail = {"message": str(exc), **exc.details}
    return HTTPException(status_code=exc.status_code, detail=detail)


@app.post("/api/devices/{key}/control/staged_autolock/begin")
async def staged_autolock_begin(
    key: str, payload: StagedAutolockBeginRequest | None = None
) -> dict:
    """Start a staged, step-by-step, identity-aware auto-lock refinement.

    409 if a staged run is already active on this device, the device is
    locked, or a one-shot `auto_lock_scan` is in flight (see
    `_ensure_no_staged_autolock_run`). Acquires a fresh frame the same way
    `auto_lock_candidates?acquire=true` does before detecting on it. The
    response carries a `hysteresis` block (`StagedAutolockHysteresis`) with
    `delta_lower_v == 0.0`, so the device's model settings are visible.
    """
    device = _get_device_or_404(key)
    session = _session_for_device(device)
    body = payload or StagedAutolockBeginRequest()
    # Refuse BEFORE triggering anything: `_trigger_and_acquire` restarts the
    # sweep (lock OFF) regardless of current state, so an already-active run,
    # a locked device, or a one-shot walk in flight must all be caught here,
    # not after the sweep has already been kicked (fix #1 / #3).
    try:
        await asyncio.to_thread(session.staged_autolock_begin_precheck)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    traces, skipped = await _trigger_and_acquire([(key, session)], None)
    if key not in traces:
        raise HTTPException(
            status_code=409, detail=skipped.get(key, "Failed to acquire trace")
        )
    settings_payload = (
        body.settings.model_dump(exclude_unset=True)
        if body.settings is not None else None
    )
    try:
        result = await asyncio.to_thread(
            session.staged_autolock_begin, settings_payload, body.ttl_s
        )
    except StagedAutolockError as exc:
        raise _staged_autolock_http_error(exc)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    _emit_log(
        level=logging.INFO,
        source="staged_autolock",
        code="staged_autolock_begin",
        message="Staged auto-lock run started.",
        device_key=key,
        details={"token": result["token"], "candidate_count": len(result["candidates"])},
    )
    return result


@app.post("/api/devices/{key}/control/staged_autolock/{token}/renew")
async def staged_autolock_renew(
    key: str, token: str, payload: StagedAutolockRenewRequest | None = None
) -> dict:
    session = _get_session(key)
    ttl_s = (payload or StagedAutolockRenewRequest()).ttl_s
    try:
        return await asyncio.to_thread(session.staged_autolock_renew, token, ttl_s)
    except StagedAutolockError as exc:
        raise _staged_autolock_http_error(exc)


@app.get("/api/devices/{key}/control/staged_autolock/")
async def staged_autolock_state(key: str) -> dict:
    session = _get_session(key)
    return await asyncio.to_thread(session.staged_autolock_state)


@app.post("/api/devices/{key}/control/staged_autolock/{token}/step")
async def staged_autolock_step(
    key: str, token: str, payload: StagedAutolockStepRequest
) -> dict:
    """Plan and apply one staged refinement step from the selected candidate.

    The selection must be the feature the PREVIOUS step's geometry change is
    predicted to have moved it to (422 otherwise, see the `hysteresis` block
    -- `StagedAutolockHysteresis`). The response carries that block for THIS
    step's own geometry change; the candidates on the new frame are annotated
    `identity_ok: false` when outside the window (base tolerance: the
    annotation cannot know the caller's extra).

    `selected.extra_tolerance_v` (>= 0, default 0) widens the enforced window
    to `tolerance_v + extra`, capped at 0.8 x the sideband spacing when one is
    known (else at `hysteresis_max_extra_tolerance_v` of extra). The response's
    `hysteresis.applied_window_v` / `selection_window` report what was applied;
    a refusal's `detail` is `{"message", "hysteresis_window": {...}}`.
    """
    session = _get_session(key)
    try:
        return await asyncio.to_thread(
            session.staged_autolock_step,
            token,
            payload.selected.frame_id,
            payload.selected.target_index,
            payload.selected.extra_tolerance_v,
        )
    except StagedAutolockError as exc:
        raise _staged_autolock_http_error(exc)
    except ValueError as exc:
        # Defensive: `session.staged_autolock_step` converts every detection
        # failure into a `StagedAutolockError(422)` itself (fix #4), but a
        # raw `ValueError` reaching here must never surface as the generic
        # 500 it used to.
        raise HTTPException(status_code=422, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.post("/api/devices/{key}/control/staged_autolock/{token}/lock")
async def staged_autolock_lock(
    key: str, token: str, payload: StagedAutolockLockRequest
) -> dict:
    session = _get_session(key)
    try:
        result = await asyncio.to_thread(
            session.staged_autolock_lock,
            token,
            payload.selected.frame_id,
            payload.selected.target_index,
            payload.selected.extra_tolerance_v,
        )
    except StagedAutolockError as exc:
        _emit_log(
            level=logging.ERROR,
            source="staged_autolock",
            code="staged_autolock_lock_failed",
            message="Staged auto-lock verification/lock failed.",
            device_key=key,
            details={
                "token": token,
                "error": str(exc),
                **(
                    {"verification": exc.details["verification"]}
                    if isinstance(exc.details, dict) and "verification" in exc.details
                    else {}
                ),
                "lock_acquisition_id": getattr(exc, "lock_acquisition_id", None),
            },
        )
        # The staged error's own detail (e.g. its verification report), with
        # the attempt's lock_acquisition_id added.
        staged_error = _staged_autolock_http_error(exc)
        raise _lock_attempt_http_error(staged_error.status_code, staged_error.detail, exc)
    except RuntimeError as exc:
        raise _lock_attempt_http_error(409, str(exc), exc)
    _emit_log(
        level=logging.INFO,
        source="staged_autolock",
        code="staged_autolock_locked",
        message="Staged auto-lock started.",
        device_key=key,
        details=_auto_lock_event_details(result),
    )
    return result


@app.post("/api/devices/{key}/control/staged_autolock/{token}/abort")
async def staged_autolock_abort(key: str, token: str) -> dict:
    session = _get_session(key)
    try:
        return await asyncio.to_thread(session.staged_autolock_abort, token)
    except StagedAutolockError as exc:
        raise _staged_autolock_http_error(exc)


@app.get(
    "/api/devices/{key}/auto-lock-scan-settings", response_model=AutoLockScanSettings
)
def get_auto_lock_scan_settings(key: str) -> dict:
    session = _get_session(key)
    return session.get_auto_lock_scan_settings()


@app.put(
    "/api/devices/{key}/auto-lock-scan-settings", response_model=AutoLockScanSettings
)
def update_auto_lock_scan_settings(key: str, payload: AutoLockScanSettings) -> dict:
    device = _get_device_or_404(key)
    session = _session_for_device(device)
    settings_payload = session.update_auto_lock_scan_settings(
        payload.model_dump(exclude_unset=True)
    )
    _persist_config_block(device, CONFIG_AUTO_LOCK_SCAN, settings_payload)
    _publish_config_update(device.key, CONFIG_AUTO_LOCK_SCAN, settings_payload)
    return settings_payload


@app.get(
    "/api/devices/{key}/lock-acceptance-settings", response_model=LockAcceptanceSettings
)
def get_lock_acceptance_settings(key: str) -> dict:
    session = _get_session(key)
    return session.get_lock_acceptance_settings()


@app.put(
    "/api/devices/{key}/lock-acceptance-settings", response_model=LockAcceptanceSettings
)
def update_lock_acceptance_settings(key: str, payload: LockAcceptanceSettings) -> dict:
    device = _get_device_or_404(key)
    session = _session_for_device(device)
    settings_payload = session.update_lock_acceptance_settings(payload.model_dump())
    _persist_config_block(device, CONFIG_LOCK_ACCEPTANCE, settings_payload)
    _publish_config_update(device.key, CONFIG_LOCK_ACCEPTANCE, settings_payload)
    return settings_payload


@app.get("/api/devices/{key}/auto-relock", response_model=AutoRelockState)
def get_auto_relock_state(key: str) -> dict:
    session = _get_session(key)
    return session.get_auto_relock_state()


@app.put("/api/devices/{key}/auto-relock", response_model=AutoRelockState)
def update_auto_relock_state(key: str, payload: AutoRelockConfig) -> dict:
    device = _get_device_or_404(key)
    session = _session_for_device(device)
    next_state = session.update_auto_relock_config(payload.model_dump())
    config_payload = next_state.get("config", {})
    _persist_config_block(device, CONFIG_AUTO_RELOCK, config_payload)
    _publish_config_update(device.key, CONFIG_AUTO_RELOCK, config_payload)
    return next_state


@app.put("/api/devices/{key}/auto-relock/enabled", response_model=AutoRelockState)
def update_auto_relock_enabled(key: str, payload: AutoRelockEnabledUpdate) -> dict:
    device = _get_device_or_404(key)
    session = _session_for_device(device)
    next_state = session.set_auto_relock_enabled(payload.enabled)
    config_payload = next_state.get("config", {})
    _persist_config_block(device, CONFIG_AUTO_RELOCK, config_payload)
    _publish_config_update(device.key, CONFIG_AUTO_RELOCK, config_payload)
    return next_state


@app.post("/api/devices/{key}/control/start_optimization")
def start_optimization(key: str, payload: RangeSelection) -> dict:
    session = _get_session(key)
    return _run_session_action(
        lambda: session.start_optimization(payload.x0, payload.x1)
    )


@app.post("/api/devices/{key}/control/start_pid_optimization")
def start_pid_optimization(key: str) -> dict:
    session = _get_session(key)
    return _run_session_action(session.start_pid_optimization)


@app.post("/api/devices/{key}/control/start_psd_acquisition")
def start_psd_acquisition(
    key: str, payload: StartPsdAcquisition | None = None
) -> dict:
    """Start a server-side broadband PSD measurement on one locked device.

    Returns immediately; the device acquires in the background and streams
    results over /api/psd/stream. 409 if the laser isn't locked.
    """
    session = _get_session(key)
    opts = payload or StartPsdAcquisition()
    result = _run_session_action(
        lambda: session.start_psd_acquisition(opts.algorithm, opts.max_decimation)
    )
    _emit_log(
        level=logging.INFO,
        source="psd",
        code="psd_acquisition_started",
        message="PSD acquisition started",
        device_key=key,
    )
    return result


@app.post("/api/devices/{key}/control/stop_psd_acquisition")
def stop_psd_acquisition(key: str) -> dict:
    session = _get_session(key)
    return _run_session_action(session.stop_psd_acquisition)


@app.post("/api/control/start_psd_acquisition")
async def start_psd_acquisition_simultaneous(body: SimultaneousStartPsd) -> dict:
    """Start PSD measurements on a set of devices in parallel.

    Each device runs the acquisition on its own CPU, so they are triggered
    concurrently. Unconnected/unlocked devices land in `skipped` instead of
    failing the whole batch.
    """
    _ensure_no_active_recovery(body.device_keys)
    pairs = [(key, session_registry.get(key)) for key in body.device_keys]
    connected = [
        (key, session)
        for key, session in pairs
        if session is not None and session.control is not None
    ]
    skipped: dict[str, str] = {
        key: "unconnected"
        for key, session in pairs
        if session is None or session.control is None
    }

    async def _start(key: str, session: DeviceSession):
        try:
            await asyncio.to_thread(
                session.start_psd_acquisition, body.algorithm, body.max_decimation
            )
            return key, None
        except (ValueError, RuntimeError) as exc:
            return key, str(exc)

    started: list[str] = []
    for key, outcome in await asyncio.gather(
        *(_start(key, session) for key, session in connected)
    ):
        if outcome is None:
            started.append(key)
            _emit_log(
                level=logging.INFO,
                source="psd",
                code="psd_acquisition_started",
                message="PSD acquisition started",
                device_key=key,
            )
        else:
            skipped[key] = outcome
    return {"started": started, "skipped": skipped}


_raw_capture_lock = threading.Lock()


@app.post("/api/control/raw_capture")
def raw_capture(body: RawCaptureIn) -> dict:
    """Record simultaneous raw error-signal blocks on locked devices.

    Blocks for about 2 s per block. The devices' plot stream pauses meanwhile,
    as during a PSD measurement; their locks are not touched.
    """
    keys = list(dict.fromkeys(body.device_keys))
    _ensure_no_active_recovery(keys)
    sessions = {}
    for key in keys:
        session = session_registry.get(key)
        if session is None or session.control is None:
            raise HTTPException(status_code=409, detail=f"{key} is not connected")
        sessions[key] = session
    if not _raw_capture_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="A raw capture is already running")
    try:
        result = raw_capture_module.capture_synchronized(
            sessions, decimation=body.decimation, blocks=body.blocks
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    finally:
        _raw_capture_lock.release()
    for key in keys:
        _emit_log(
            level=logging.INFO,
            source="psd",
            code="raw_capture_done",
            message=f"Raw capture: {body.blocks} blocks at decimation {body.decimation}",
            device_key=key,
        )
    return result


@app.post("/api/control/stop_psd_acquisition")
async def stop_psd_acquisition_simultaneous(body: DeviceKeysIn) -> dict:
    _ensure_no_active_recovery(body.device_keys)
    connected = [
        (key, session)
        for key in body.device_keys
        if (session := session_registry.get(key)) is not None
        and session.control is not None
    ]

    async def _stop(key: str, session: DeviceSession):
        try:
            await asyncio.to_thread(session.stop_psd_acquisition)
            return key, None
        except (ValueError, RuntimeError) as exc:
            return key, str(exc)

    stopped: list[str] = []
    skipped: dict[str, str] = {}
    for key, outcome in await asyncio.gather(
        *(_stop(key, session) for key, session in connected)
    ):
        if outcome is None:
            stopped.append(key)
        else:
            skipped[key] = outcome
    return {"stopped": stopped, "skipped": skipped}


@app.post("/api/devices/{key}/control/stop_lock")
def stop_lock(key: str) -> dict:
    session = _get_session(key)
    return _run_session_action(session.stop_lock)


@app.post("/api/devices/{key}/control/stop_task")
def stop_task(key: str, payload: StopTask) -> dict:
    session = _get_session(key)
    return _run_session_action(lambda: session.stop_task(payload.use_new_parameters))


@app.post("/api/devices/{key}/control/shutdown_server")
def shutdown_server(key: str) -> dict:
    session = _get_session(key)
    return _run_session_action(session.shutdown_server)


@app.post("/api/devices/{key}/logging/start")
def start_logging(key: str, payload: LoggingStart) -> dict:
    device = _get_device_or_404(key)
    session = _session_for_device(device)
    try:
        state = session.logging_start(payload.interval)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    _persist_influx_logging_state(device, state)
    _publish_status_update(device.key, session)
    return {"ok": True}


@app.post("/api/devices/{key}/logging/stop")
def stop_logging(key: str) -> dict:
    device = _get_device_or_404(key)
    session = _session_for_device(device)
    try:
        state = session.logging_stop()
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    _persist_influx_logging_state(device, state)
    _publish_status_update(device.key, session)
    return {"ok": True}


@app.patch("/api/devices/{key}/logging/param/{name}")
def update_logging_param(key: str, name: str, payload: LoggingParamUpdate) -> dict:
    device = _get_device_or_404(key)
    session = _session_for_device(device)
    try:
        state = session.logging_set_param(name, payload.enabled)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    _persist_influx_logging_state(device, state)
    return {"ok": True}


@app.put("/api/devices/{key}/logging/params")
def update_logging_params(key: str, payload: LoggingParamsUpdate) -> dict:
    device = _get_device_or_404(key)
    session = _session_for_device(device)
    try:
        state = session.logging_set_params(payload.names)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    _persist_influx_logging_state(device, state)
    return {"ok": True}


@app.get("/api/devices/{key}/logging/credentials")
def get_logging_credentials(key: str) -> dict:
    session = _get_session(key)
    try:
        credentials = session.logging_get_credentials()
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    # Cache them for the gateway-side temperature write so the telemetry poll
    # never needs an RPyC round trip of its own.
    telemetry_manager.set_influx_credentials(key, credentials)
    return {
        "url": credentials.url,
        "org": credentials.org,
        "token": credentials.token,
        "bucket": credentials.bucket,
        "measurement": credentials.measurement,
    }


# One RPyC round trip per board. Bounded per device AND capped in width: a few
# boards with a wedged RPyC lock must not turn "open the InfluxDB panel" into a
# request that hangs for as long as the slowest board, nor fill the loop's
# default executor (which also serves /api/devices/statuses) with blocked
# threads. A timed-out lookup leaves its worker thread blocked until RPyC gives
# up -- the same trade RpTelemetryManager._resolve_credentials_bounded makes --
# so the width cap is what keeps that bounded.
BULK_CREDENTIALS_TIMEOUT_S = 5.0
BULK_CREDENTIALS_CONCURRENCY = 8


@app.get("/api/devices/logging/credentials")
async def get_all_logging_credentials() -> dict[str, dict]:
    """Every device's InfluxDB credentials in one call.

    Fetching them one key at a time meant the operator had to select each board
    in the UI dropdown before its settings were readable -- and since this is
    also what primes the telemetry credential cache, boards nobody clicked
    stayed unprimed. Disconnected devices are reported, not skipped: "this
    board has no settings because it is offline" is what the UI needs to show,
    and it costs no round trip.
    """
    devices = device_store.list_devices()
    semaphore = asyncio.Semaphore(BULK_CREDENTIALS_CONCURRENCY)

    def _credentials_for(device: Device) -> dict:
        session = _session_for_device(device)
        if not getattr(session, "connected", False):
            return {"connected": False, "credentials": None, "error": None}
        credentials = session.logging_get_credentials()
        # Same cache priming as the per-device endpoint, so one panel open
        # primes the whole fleet for the gateway-side temperature write.
        telemetry_manager.set_influx_credentials(device.key, credentials)
        return {
            "connected": True,
            "credentials": {
                "url": credentials.url,
                "org": credentials.org,
                "token": credentials.token,
                "bucket": credentials.bucket,
                "measurement": credentials.measurement,
            },
            "error": None,
        }

    async def _bounded(device: Device) -> tuple[str, dict]:
        async with semaphore:
            try:
                entry = await asyncio.wait_for(
                    asyncio.to_thread(_credentials_for, device),
                    timeout=BULK_CREDENTIALS_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                entry = {
                    "connected": True,
                    "credentials": None,
                    "error": "Timed out reading InfluxDB credentials",
                }
            except Exception as exc:  # noqa: BLE001 - one board must not fail the batch
                logger.warning(
                    "bulk influx credential lookup failed for device=%s",
                    device.key,
                    exc_info=True,
                )
                entry = {"connected": True, "credentials": None, "error": str(exc)}
            return device.key, entry

    results = await asyncio.gather(*(_bounded(device) for device in devices))
    return {key: entry for key, entry in results}


@app.put("/api/devices/{key}/logging/credentials")
def update_logging_credentials(key: str, payload: InfluxCredentials) -> dict:
    session = _get_session(key)
    credentials = InfluxDBCredentials(**payload.model_dump())
    try:
        success, message = session.logging_update_credentials(credentials)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if success:
        telemetry_manager.set_influx_credentials(key, credentials)
    return {"success": success, "message": message}


# --- Red Pitaya telemetry (Zynq die temperature) ------------------------
#
# Management actions (install/uninstall/start/stop/restart/service status) are
# blocking SSH calls and run on a worker thread so they never occupy the event
# loop. The read paths below are cache-only.


async def _telemetry_action(key: str, action, *args) -> dict:
    device = _get_device_or_404(key)
    try:
        return await _run_telemetry_ssh(action, device, *args)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.get("/api/devices/{key}/telemetry")
def get_telemetry(key: str) -> dict:
    _get_device_or_404(key)
    return telemetry_manager.status_fields(key)


@app.post("/api/devices/{key}/telemetry/install")
async def install_telemetry(key: str) -> dict:
    return await _telemetry_action(key, telemetry_manager.install)


@app.post("/api/devices/{key}/telemetry/uninstall")
async def uninstall_telemetry(key: str) -> dict:
    return await _telemetry_action(key, telemetry_manager.uninstall)


@app.post("/api/devices/{key}/telemetry/start")
async def start_telemetry(key: str) -> dict:
    return await _telemetry_action(key, telemetry_manager.start_service)


@app.post("/api/devices/{key}/telemetry/stop")
async def stop_telemetry(key: str) -> dict:
    return await _telemetry_action(key, telemetry_manager.stop_service)


@app.post("/api/devices/{key}/telemetry/restart")
async def restart_telemetry(key: str) -> dict:
    return await _telemetry_action(key, telemetry_manager.restart_service)


@app.get("/api/devices/{key}/telemetry/service")
async def telemetry_service_status(key: str) -> dict:
    return await _telemetry_action(key, telemetry_manager.service_status)


@app.post("/api/devices/{key}/telemetry/read")
async def read_telemetry_now(key: str) -> dict:
    device = _get_device_or_404(key)
    return await telemetry_manager.read_temperature(device)


async def _telemetry_bulk(
    device_keys: list[str], action
) -> tuple[list[tuple[str, dict]], list[str]]:
    """Run one telemetry SSH action across several boards, independently.

    Returns the per-device results and the keys that named no device. Boards are
    handled concurrently but each failure is reported per device; one
    unreachable board never fails the batch.

    Devices are resolved through `device_store` rather than `session_registry`:
    telemetry actions touch the stored device record and must work on a board
    that is not connected -- which, after a power cut, is all of them.
    """
    devices = []
    missing: list[str] = []
    for key in device_keys:
        device = device_store.get_device(key)
        if device is None:
            missing.append(key)
        else:
            devices.append(device)

    # Concurrency is bounded by the shared telemetry SSH pool (see
    # _get_telemetry_ssh_executor); the gather below simply queues onto it.
    async def _run(device) -> tuple[str, dict]:
        try:
            result = await _run_telemetry_ssh(action, device)
        except Exception as exc:  # noqa: BLE001 - per-device error, not a batch failure
            return device.key, {"ok": False, "error": str(exc)}
        return device.key, result

    results = await asyncio.gather(*(_run(device) for device in devices))
    return list(results), missing


@app.post("/api/telemetry/install")
async def install_telemetry_many(payload: DeviceKeysIn) -> dict:
    """Install/update telemetry on several boards, one SSH session each."""
    results, missing = await _telemetry_bulk(
        payload.device_keys, telemetry_manager.install
    )
    installed = [key for key, result in results if result.get("ok")]
    failed = {key: result.get("error", "") for key, result in results if not result.get("ok")}
    for key in missing:
        failed[key] = "Device not found"
    return {"installed": installed, "failed": failed}


@app.post("/api/telemetry/start")
async def start_telemetry_many(payload: DeviceKeysIn) -> dict:
    """Start the telemetry service on several boards, one SSH session each.

    The companion to install-all: after a batch of board reboots every daemon is
    down, and the per-device menu is twelve visits away.

    Boards whose install record says "not installed" are still attempted. The
    record can be stale, `systemctl start` on a board with no unit fails fast,
    and skipping would quietly do nothing to a board that is in fact fine.
    """
    results, missing = await _telemetry_bulk(
        payload.device_keys, telemetry_manager.start_service
    )
    started: list[str] = []
    failed: dict[str, str] = {}
    for key, result in results:
        if not result.get("ok"):
            failed[key] = result.get("error", "")
        elif result.get("active"):
            started.append(key)
        else:
            # `systemctl start` reports success for a unit that dies straight
            # afterwards. Counting that as started would be a green result for
            # a service that is not running -- the single-device UI already
            # refuses to do so, and the batch summary must not either.
            state = result.get("state") or "inactive"
            failed[key] = f"start was accepted but the service is {state}"
    for key in missing:
        failed[key] = "Device not found"
    return {"started": started, "failed": failed}


# --- Board diagnostics ---------------------------------------------------
#
# Answers "why did this board reset / why did linien-server die?" with evidence
# rather than inference. All of it is operator-triggered: nothing below runs on
# a timer, because SSH is deliberately absent from every monitoring path.


@app.get("/api/devices/{key}/events")
def get_board_events(key: str, limit: int = BOARD_EVENT_LIMIT) -> dict:
    """The device's retained timeline. Cache read; no I/O, no SSH.

    Clamped to what the store actually retains, rather than to a larger number
    it would silently cut down anyway.
    """
    _get_device_or_404(key)
    safe_limit = max(1, min(int(limit), BOARD_EVENT_LIMIT))
    return {"events": board_event_store.events(key, limit=safe_limit)}


@app.post("/api/devices/{key}/diagnostics/collect")
async def collect_board_diagnostics(key: str) -> dict:
    device = _get_device_or_404(key)
    return await _run_diagnostics_ssh(board_diagnostics.collect_diagnostics, device)


@app.post("/api/devices/{key}/diagnostics/clear-reset-cause")
async def clear_reset_cause(key: str) -> dict:
    """Zero the board's recorded reset causes.

    The register accumulates and carries no timestamp, so an old board reads
    as every cause it has ever seen. Clearing after reading is what makes the
    next reading mean "since I last looked".

    Deliberately not folded into `collect`: an automatic clear on every read
    would let a second collect erase a cause nobody had looked at yet. It is
    also the only hardware write in the feature, so it stays an explicit
    operator action, and the reading it destroys is recorded in the timeline
    before it goes.
    """
    device = _get_device_or_404(key)
    result = await _run_diagnostics_ssh(board_diagnostics.clear_reboot_status, device)
    if result.get("ok"):
        board_event_store.record(
            key,
            KIND_RESET_CAUSE_CLEARED,
            detail=(
                "Reset causes cleared. Before: "
                + (result.get("before_description") or "unknown")
            ),
        )
        _emit_log(
            logging.INFO,
            "board_diagnostics",
            "reset_cause_cleared",
            "Reset-cause register cleared on the Red Pitaya.",
            key,
        )
    return result


@app.post("/api/devices/{key}/diagnostics/enable-persistent-log")
async def enable_persistent_log(key: str) -> dict:
    """Make this board's journal survive a reboot.

    The one write in the diagnostics feature, and the one that makes the rest
    worth having: until it runs, a board that resets takes the explanation with
    it.
    """
    device = _get_device_or_404(key)
    try:
        result = await _run_diagnostics_ssh(
            board_diagnostics.enable_persistent_journal, device
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    _emit_log(
        logging.INFO,
        "board_diagnostics",
        "persistent_log_enabled",
        "Persistent logging enabled on the Red Pitaya.",
        key,
    )
    board_event_store.record(
        key,
        KIND_PERSISTENT_LOG_ENABLED,
        detail="Persistent journald storage enabled; logs now survive a reboot.",
    )
    return result


@app.post("/api/diagnostics/enable-persistent-log")
async def enable_persistent_log_many(payload: DeviceKeysIn) -> dict:
    """One-time fleet-wide setup, per device but concurrent.

    Twelve boards each needing this once is the same friction the bulk
    telemetry actions exist to remove.
    """
    devices = []
    missing: list[str] = []
    for device_key in payload.device_keys:
        device = device_store.get_device(device_key)
        if device is None:
            missing.append(device_key)
        else:
            devices.append(device)

    async def _enable(device) -> tuple[str, dict]:
        try:
            result = await _run_diagnostics_ssh(
                board_diagnostics.enable_persistent_journal, device
            )
        except Exception as exc:  # noqa: BLE001 - per-device, not a batch failure
            return device.key, {"ok": False, "error": str(exc)}
        return device.key, result

    results = await asyncio.gather(*(_enable(device) for device in devices))
    enabled: list[str] = []
    failed: dict[str, str] = {}
    for device_key, result in results:
        if result.get("ok"):
            enabled.append(device_key)
            board_event_store.record(
                device_key,
                KIND_PERSISTENT_LOG_ENABLED,
                detail="Persistent journald storage enabled; logs now survive a reboot.",
            )
        else:
            failed[device_key] = result.get("error", "")
    for device_key in missing:
        failed[device_key] = "Device not found"
    return {"enabled": enabled, "failed": failed}


_STUCK_CAPTURE_INSTALLED_DETAIL = (
    "Stuck-thread capture installed; threads stuck in the kernel are now "
    "recorded in " + stuck_capture.REPORT_DIR + "."
)


@app.post("/api/devices/{key}/diagnostics/stuck-capture/install")
async def install_stuck_capture(key: str) -> dict:
    """Install the once-a-minute stuck-thread capture on this board.

    A script, a systemd unit and a timer; see stuck_capture.py. The reports
    come back in the diagnostics bundle's `stuck_tasks` section.
    """
    device = _get_device_or_404(key)
    try:
        result = await _run_diagnostics_ssh(stuck_capture.install, device)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    board_event_store.record(
        key, KIND_STUCK_CAPTURE_INSTALLED, detail=_STUCK_CAPTURE_INSTALLED_DETAIL
    )
    _emit_log(
        logging.INFO,
        "board_diagnostics",
        "stuck_capture_installed",
        "Stuck-thread capture installed on the Red Pitaya.",
        key,
    )
    return result


@app.post("/api/devices/{key}/diagnostics/stuck-capture/uninstall")
async def uninstall_stuck_capture(key: str) -> dict:
    """Remove the capture's timer, unit and script. Reports already written stay."""
    device = _get_device_or_404(key)
    try:
        result = await _run_diagnostics_ssh(stuck_capture.uninstall, device)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    board_event_store.record(
        key,
        KIND_STUCK_CAPTURE_REMOVED,
        detail="Stuck-thread capture removed; earlier reports were kept.",
    )
    _emit_log(
        logging.INFO,
        "board_diagnostics",
        "stuck_capture_removed",
        "Stuck-thread capture removed from the Red Pitaya.",
        key,
    )
    return result


@app.post("/api/diagnostics/stuck-capture/install")
async def install_stuck_capture_many(payload: DeviceKeysIn) -> dict:
    """Install the capture on several boards at once, per device but concurrent."""
    devices = []
    missing: list[str] = []
    for device_key in payload.device_keys:
        device = device_store.get_device(device_key)
        if device is None:
            missing.append(device_key)
        else:
            devices.append(device)

    async def _install(device) -> tuple[str, dict]:
        try:
            result = await _run_diagnostics_ssh(stuck_capture.install, device)
        except Exception as exc:  # noqa: BLE001 - per-device, not a batch failure
            return device.key, {"ok": False, "error": str(exc)}
        return device.key, result

    results = await asyncio.gather(*(_install(device) for device in devices))
    installed: list[str] = []
    failed: dict[str, str] = {}
    for device_key, result in results:
        if result.get("ok"):
            installed.append(device_key)
            board_event_store.record(
                device_key,
                KIND_STUCK_CAPTURE_INSTALLED,
                detail=_STUCK_CAPTURE_INSTALLED_DETAIL,
            )
        else:
            failed[device_key] = result.get("error", "")
    for device_key in missing:
        failed[device_key] = "Device not found"
    return {"installed": installed, "failed": failed}


@app.get("/api/postgres/manual-lock", response_model=PostgresManualLockState)
def get_postgres_manual_lock_state() -> dict:
    return lock_result_postgres.get_state()


@app.put("/api/postgres/manual-lock", response_model=PostgresManualLockState)
def update_postgres_manual_lock_state(payload: PostgresManualLockConfig) -> dict:
    return lock_result_postgres.update_config(payload.model_dump())


@app.post("/api/postgres/manual-lock/test")
def test_postgres_manual_lock_state() -> dict:
    ok, detail = lock_result_postgres.test_connection()
    return {
        "ok": ok,
        "detail": detail,
        "state": lock_result_postgres.get_state(),
    }


def _choice(name: str, value: str | None, allowed: tuple[str, ...]) -> str | None:
    if value is None or value in allowed:
        return value
    raise HTTPException(
        status_code=422, detail=f"{name} must be one of {', '.join(allowed)}."
    )


def _includes(include: str | None) -> frozenset[str]:
    groups = frozenset(item.strip() for item in (include or "").split(",") if item.strip())
    unknown = groups - set(INCLUDE_GROUPS)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"include accepts {', '.join(sorted(INCLUDE_GROUPS))}; "
            f"got {', '.join(sorted(unknown))}.",
        )
    return groups


@app.get("/api/devices/{key}/lock-acquisitions")
def list_lock_acquisitions(
    key: str,
    since: float | None = Query(None, description="Attempts at or after (Unix s)."),
    until: float | None = Query(None, description="Attempts before (Unix s)."),
    lock_source: str | None = None,
    verification_status: str | None = None,
    lock_command_status: str | None = None,
    success: bool | None = None,
    include: str | None = Query(
        None, description="Comma-separated extras: traces, config, refinement, post_lock."
    ),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> dict:
    """Lock-acquisition history of one device, newest attempt first.

    Read-only. Metadata only unless ``include`` asks for the traces, the Linien
    configuration snapshot or the refinement history. Served from PostgreSQL
    when reachable, otherwise from the gateway's local spool; ``source`` says
    which. Records of a device that has since been removed stay queryable.
    """
    return {
        "device_key": key,
        **_list_lock_acquisitions(
            key, since, until, lock_source, verification_status,
            lock_command_status, success, include, limit, offset,
        ),
    }


@app.get("/api/lock-acquisitions")
def list_all_lock_acquisitions(
    device_key: str | None = Query(None, description="Only this device."),
    since: float | None = Query(None, description="Attempts at or after (Unix s)."),
    until: float | None = Query(None, description="Attempts before (Unix s)."),
    lock_source: str | None = None,
    verification_status: str | None = None,
    lock_command_status: str | None = None,
    success: bool | None = None,
    include: str | None = Query(
        None, description="Comma-separated extras: traces, config, refinement, post_lock."
    ),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> dict:
    """Lock-acquisition history of every device (or one), newest attempt first.

    Same filters and response as the per-device list.
    """
    return {
        "device_key": device_key,
        **_list_lock_acquisitions(
            device_key, since, until, lock_source, verification_status,
            lock_command_status, success, include, limit, offset,
        ),
    }


def _list_lock_acquisitions(
    device_key: str | None,
    since: float | None,
    until: float | None,
    lock_source: str | None,
    verification_status: str | None,
    lock_command_status: str | None,
    success: bool | None,
    include: str | None,
    limit: int,
    offset: int,
) -> dict:
    filters = RecordFilters(
        since=since,
        until=until,
        lock_source=_choice("lock_source", lock_source, LOCK_SOURCES),
        verification_status=_choice(
            "verification_status", verification_status, VERIFICATION_STATUSES
        ),
        lock_command_status=_choice(
            "lock_command_status", lock_command_status, LOCK_COMMAND_STATUSES
        ),
        success=success,
    )
    return lock_result_postgres.list_records(
        device_key=device_key,
        filters=filters,
        include=_includes(include),
        limit=limit,
        offset=offset,
    )


@app.get("/api/lock-acquisitions/{lock_acquisition_id}")
def get_lock_acquisition(lock_acquisition_id: str) -> dict:
    """One lock-acquisition record by its ID, with its Linien configuration
    snapshot, traces and refinement history."""
    try:
        canonical = str(uuid.UUID(lock_acquisition_id))
    except ValueError:
        raise HTTPException(status_code=422, detail="Not a lock_acquisition_id (UUID).")
    record = lock_result_postgres.get_record(canonical)
    if record is None:
        raise HTTPException(status_code=404, detail="Lock acquisition not found.")
    return record


def _saved_settings_for(key: str, lock_acquisition_id: str) -> dict[str, Any]:
    """The Linien parameter values saved in a record of this device."""
    record = get_lock_acquisition(lock_acquisition_id)
    if record.get("device_key") != key:
        raise HTTPException(
            status_code=409,
            detail="This lock record belongs to another device.",
        )
    config = record.get("linien_config")
    saved = config.get("parameters") if isinstance(config, dict) else None
    if not isinstance(saved, dict) or not saved:
        raise HTTPException(
            status_code=422,
            detail="This lock record has no saved Linien settings.",
        )
    return saved


@app.get("/api/devices/{key}/lock-acquisitions/{lock_acquisition_id}/settings")
def compare_lock_acquisition_settings(key: str, lock_acquisition_id: str) -> dict:
    """The record's saved Linien settings next to the board's current values."""
    saved = _saved_settings_for(key, lock_acquisition_id)
    session = _get_session(key)
    try:
        comparison = session.compare_saved_settings(saved)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"device_key": key, "lock_acquisition_id": lock_acquisition_id, **comparison}


@app.post("/api/devices/{key}/lock-acquisitions/{lock_acquisition_id}/restore-settings")
def restore_lock_acquisition_settings(
    key: str, lock_acquisition_id: str, payload: RestoreSettingsRequest | None = None
) -> dict:
    """Write the record's saved settings back to the board.

    Restorable parameters that differ only, in one register write. Refused
    (409) while the device is locked, disconnected or in a staged run.
    """
    saved = _saved_settings_for(key, lock_acquisition_id)
    session = _get_session(key)
    try:
        applied = session.restore_saved_settings(
            saved, None if payload is None else payload.names
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {
        "device_key": key,
        "lock_acquisition_id": lock_acquisition_id,
        "applied": applied,
    }


@app.get("/api/logs/tail", response_model=LogTailResponse)
def get_logs_tail(limit: int = 500) -> dict:
    safe_limit = max(1, min(int(limit), 5_000))
    return {"entries": log_store.tail(limit=safe_limit)}


@app.delete("/api/logs")
def clear_logs() -> dict:
    return {"ok": True, "cleared": log_store.clear()}


@app.get("/api/psd/tail")
def get_psd_tail(limit: int = 200) -> dict:
    safe_limit = max(1, min(int(limit), 1_000))
    return {"entries": psd_store.tail(limit=safe_limit)}


@app.delete("/api/psd")
def clear_psd() -> dict:
    return {"ok": True, "cleared": psd_store.clear()}


@app.websocket("/api/psd/stream")
async def stream_psd(websocket: WebSocket) -> None:
    await websocket.accept()
    q = psd_store.subscribe(maxsize=500)

    async def _wait_for_disconnect() -> None:
        try:
            while True:
                await websocket.receive()
        except WebSocketDisconnect:
            return

    disconnect_task = asyncio.create_task(_wait_for_disconnect())
    try:
        while True:
            get_task = asyncio.create_task(q.get())
            done, _pending = await asyncio.wait(
                {get_task, disconnect_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if disconnect_task in done:
                get_task.cancel()
                break
            payload = get_task.result()
            await websocket.send_json(payload)
    except WebSocketDisconnect:
        pass
    finally:
        disconnect_task.cancel()
        psd_store.unsubscribe(q)


@app.websocket("/api/logs/stream")
async def stream_logs(websocket: WebSocket) -> None:
    await websocket.accept()
    q = log_store.subscribe(maxsize=500)

    async def _wait_for_disconnect() -> None:
        # receive() raises WebSocketDisconnect when the client goes away,
        # even during quiet periods when no log payloads are flowing.
        try:
            while True:
                await websocket.receive()
        except WebSocketDisconnect:
            return

    disconnect_task = asyncio.create_task(_wait_for_disconnect())
    try:
        while True:
            get_task = asyncio.create_task(q.get())
            done, _pending = await asyncio.wait(
                {get_task, disconnect_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if disconnect_task in done:
                # Client gone — stop promptly instead of blocking on q.get()
                # until the next (maybe far-off) log arrives. (#23)
                get_task.cancel()
                break
            payload = get_task.result()
            await websocket.send_json(payload)
    except WebSocketDisconnect:
        pass
    finally:
        disconnect_task.cancel()
        log_store.unsubscribe(q)


@app.websocket("/api/devices/{key}/stream")
async def stream_device(websocket: WebSocket, key: str) -> None:
    # Reject unknown keys before lock_for() so they can't allocate per-key
    # locks that are never freed. (#53)
    if device_store.get_device(key) is None:
        await websocket.close(code=1008)
        return
    max_fps = None
    detail = websocket.query_params.get("detail") or "full"
    if detail not in {"summary", "full"}:
        detail = "full"
    raw_max = websocket.query_params.get("max_fps")
    if raw_max is not None:
        try:
            max_fps = float(raw_max)
            if max_fps <= 0:
                max_fps = None
        except ValueError:
            max_fps = None
    # Binary protocol opt-in. Clients that pass `binary=1` get plot
    # frames as binary WebSocket messages (encode_plot_frame_binary
    # format). Others continue receiving JSON-encoded frames.
    binary_param = websocket.query_params.get("binary") or "0"
    binary = binary_param == "1" or binary_param.lower() == "true"
    await websocket.accept()

    # Register BEFORE sending the snapshot. The handshake payload used to be
    # written directly to the socket first, which left a window (previously
    # ~90 sequential sends wide) in which anything published by the session —
    # notably the status published by connect() — was dropped on the floor.
    # Plot frames self-heal on the next frame, but status is only published on
    # transitions and the client's backstop poll skips streaming devices, so a
    # lost "connected" left the UI greyed out as "Not connected" indefinitely
    # while frames flowed behind it.
    #
    # Registering first means those publishes queue behind the snapshot
    # instead. `send_initial` routes the snapshot through the same per-
    # connection sender task as broadcasts, so there is still exactly one
    # writer on the socket and ordering is preserved.
    await manager.register(
        key, websocket, max_fps=max_fps, detail=detail, binary=binary, accept=False
    )

    async def safe_send_initial(payload: dict) -> bool:
        try:
            return await manager.send_initial(key, websocket, payload)
        except WebSocketDisconnect:
            return False

    try:
        # Snapshot after registering (see above). Taken later than the
        # registration, so it is never older than anything already queued.
        try:
            with session_registry.lock_for(key):
                snapshot = _get_session(key).snapshot()
        except HTTPException:
            # Device deleted between the check above and here.
            return

        params_payload: dict[str, Any] = {}
        for name, value in snapshot.get("params", {}).items():
            encoded = to_jsonable(value)
            if encoded is UNSERIALIZABLE:
                continue
            params_payload[name] = encoded
        # One coalesced message rather than one per parameter — see
        # DeviceSession._publish_param_snapshot.
        if params_payload:
            if not await safe_send_initial(
                {"type": "param_snapshot", "params": params_payload}
            ):
                return
        if snapshot.get("plot_frame") is not None:
            plot_frame = manager.filter_plot_frame(snapshot["plot_frame"], detail)
            if not await safe_send_initial(plot_frame):
                return
        if not await safe_send_initial(
            {"type": "status", **snapshot.get("status", {})}
        ):
            return

        while True:
            raw = await websocket.receive_text()
            # Best-effort control channel: clients can send
            # `{"type":"set_max_fps","value":N}` to retune the per-
            # connection FPS cap without closing and reopening the
            # socket. Anything we can't parse is silently ignored —
            # this stays backwards-compatible with clients that never
            # send anything (the previous behaviour).
            if not raw:
                continue
            try:
                payload = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            if payload.get("type") == "set_max_fps":
                value = payload.get("value")
                if value is None:
                    manager.update_max_fps(key, websocket, None)
                else:
                    try:
                        manager.update_max_fps(key, websocket, float(value))
                    except (ValueError, TypeError):
                        pass
    except WebSocketDisconnect:
        pass
    finally:
        # Always unregister, not just on a clean WebSocketDisconnect — any
        # receive error (e.g. a protocol error) must still release the
        # connection + its sender task in the manager. (#22)
        await manager.unregister(key, websocket)


app.mount("/assets", StaticFiles(directory=ASSETS_DIR, check_dir=False), name="assets")


def _index_file_response():
    index_file = WEB_DIST_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return PlainTextResponse("UI not built", status_code=404)


@app.get("/", include_in_schema=False)
def serve_root():
    return _index_file_response()


@app.get("/{path:path}", include_in_schema=False)
def serve_spa(path: str):
    if path.startswith("api") or path.startswith("docs") or path == "openapi.json":
        raise HTTPException(status_code=404, detail="Not Found")
    return _index_file_response()


def main() -> None:
    # Honor config.json (apiHost/apiPort) like run.py, instead of hardcoding,
    # so the installed `linien-gateway` console script and `python run.py`
    # bind the same interface/port. (The Docker image passes --host/--port to
    # uvicorn directly, so it is unaffected.)
    uvicorn.run(
        "app.main:app",
        host=get_api_host(),
        port=get_api_port(),
        reload=False,
        # See run.py for the rationale behind both flags.
        ws_per_message_deflate=True,
    )


if __name__ == "__main__":
    main()
