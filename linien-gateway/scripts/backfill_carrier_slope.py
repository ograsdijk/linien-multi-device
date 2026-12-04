"""Recompute the discriminator slope of old lock records with the carrier fit.

Records with characterization version 1 hold the straight-line slope, which
reads 1.5-3x low on cavity carriers (see ``_fit_carrier_dispersion``). Each
record stores its raw trace, the sweep geometry and the crossing the detector
picked, so the slope can be recomputed in place:

- the crossing, its slope sign and the Hz/V calibration are kept as stored
  (the detection is not re-run: its settings at the time are not recorded);
- only the slope is refitted, at that crossing, on the stored trace;
- a record is upgraded only when the dispersion fit accepts the carrier.
  Otherwise it is left exactly as it is (still version 1);
- the old values are kept inside the characterization under ``backfill``.

Dry run (default) reads the records through the gateway's read-only API and
prints old -> new per record; nothing is written:

    uv run python scripts/backfill_carrier_slope.py --gateway http://10.10.222.31:8000

Apply (on the gateway host, with its PostgreSQL config) writes the same
changes, in one transaction, only to rows still at version 1:

    uv run python scripts/backfill_carrier_slope.py --apply

Or write the same changes as one SQL transaction, to run with psql (for
example inside the Postgres container):

    uv run python scripts/backfill_carrier_slope.py --gateway http://10.10.222.31:8000 \\
        --sql backfill.sql
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.auto_lock_scan import (  # noqa: E402
    AutoLockScanSettings,
    _carrier_slope_v_per_v,
    _moving_average,
    _sanitize_trace,
)
from app.lock_characterization import (  # noqa: E402
    CARRIER_WELL_RESOLVED_SAMPLES,
    CHARACTERIZATION_VERSION,
)
from app.manual_lock_record import _json_safe  # noqa: E402

FROM_VERSION = 1


def recompute(record: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """(new characterization, outcome) for one record; None leaves it as is."""
    char = record.get("characterization")
    if not isinstance(char, dict):
        return None, "no_characterization"
    if char.get("version") != FROM_VERSION:
        return None, f"version_{char.get('version')}"
    if char.get("status") != "ok":
        return None, f"status_{char.get('status')}"
    trace_y = record.get("trace_y")
    amplitude = record.get("sweep_amplitude_v")
    crossing = char.get("zero_crossing_index")
    rising = char.get("target_slope_rising")
    if not trace_y or amplitude is None or crossing is None or rising is None:
        return None, "missing_trace_or_crossing"
    raw = _sanitize_trace(np.asarray([np.nan if v is None else v for v in trace_y], float))
    n = len(raw)
    if n < 4 or abs(float(amplitude)) <= 1e-12:
        return None, "degenerate_sweep_axis"
    vps = 2.0 * abs(float(amplitude)) / (n - 1)

    calibration = char.get("frequency_calibration")
    hz_per_v = None
    sideband_pts = None
    if isinstance(calibration, dict):
        hz_per_v = calibration.get("hz_per_sweep_v")
        sb_v = calibration.get("sideband_offset_sweep_v")
        if sb_v:
            sideband_pts = abs(float(sb_v)) / vps

    smooth = AutoLockScanSettings().smooth_window_pts
    slope, method, fit = _carrier_slope_v_per_v(
        error_raw=raw,
        error_smoothed=_moving_average(raw, smooth),
        crossing_idx_float=float(crossing),
        slope_rising=bool(rising),
        half_range_pts=2,  # only used by the line fit, which is not applied here
        sweep_amplitude_v=float(amplitude),
        sideband_offset_pts=sideband_pts,
    )
    if method != "dispersion_fit" or fit is None or slope is None:
        return None, "fit_rejected"

    new = copy.deepcopy(char)
    new["version"] = CHARACTERIZATION_VERSION
    new["slope_error_v_per_sweep_v"] = float(slope)
    new["slope_method"] = method
    new["carrier_fit"] = {
        "width_sweep_v": float(fit.width_samples) * vps,
        "width_samples": float(fit.width_samples),
        "residual_fraction": float(fit.residual_fraction),
        "n_samples": int(fit.n_samples),
    }
    if hz_per_v and char.get("discriminator_slope_v_per_mhz") is not None:
        new["discriminator_slope_v_per_mhz"] = abs(float(slope)) / float(hz_per_v) * 1e6
    notes = [note for note in (char.get("notes") or []) if note != "slope_not_resolvable"]
    if fit.width_samples < CARRIER_WELL_RESOLVED_SAMPLES:
        notes.append("carrier_under_resolved")
    new["notes"] = notes
    new["backfill"] = {
        "from_version": FROM_VERSION,
        "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "method": "slope refitted at the stored crossing; detection not re-run",
        "previous": {
            "slope_error_v_per_sweep_v": char.get("slope_error_v_per_sweep_v"),
            "discriminator_slope_v_per_mhz": char.get("discriminator_slope_v_per_mhz"),
            "notes": char.get("notes"),
        },
    }
    return new, "upgraded"


def _get_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.load(response)


def records_from_gateway(base: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = _get_json(
            f"{base.rstrip('/')}/api/lock-acquisitions?include=traces&limit=200&offset={offset}"
        )
        if page.get("source") != "postgres":
            raise SystemExit(f"gateway served records from {page.get('source')!r}, not postgres")
        items = page.get("items") or []
        records.extend(items)
        if len(items) < 200:
            return records
        offset += 200


def _fmt(value: Any, spec: str = ".4f") -> str:
    return "-" if value is None else format(float(value), spec)


def report(results: list[tuple[dict[str, Any], dict[str, Any] | None, str]]) -> None:
    print(f"{'attempt (UTC)':19}  {'laser':16} {'old V/MHz':>9} {'new V/MHz':>9} "
          f"{'ratio':>5} {'width':>6} {'resid':>5}  outcome")
    by_laser: dict[str, list[float]] = {}
    outcomes: dict[str, int] = {}
    for record, new, outcome in sorted(results, key=lambda r: r[0]["attempt_started_at"]):
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        old_char = record.get("characterization") or {}
        old = old_char.get("discriminator_slope_v_per_mhz")
        new_v = None if new is None else new.get("discriminator_slope_v_per_mhz")
        fit = (new or {}).get("carrier_fit") or {}
        ratio = new_v / old if new_v and old else None
        when = dt.datetime.fromtimestamp(record["attempt_started_at"], dt.timezone.utc)
        print(f"{when:%Y-%m-%d %H:%M:%S}  {(record.get('laser_name') or '')[:16]:16} "
              f"{_fmt(old):>9} {_fmt(new_v):>9} {_fmt(ratio, '.2f'):>5} "
              f"{_fmt(fit.get('width_samples'), '.1f'):>6} "
              f"{_fmt(fit.get('residual_fraction'), '.3f'):>5}  {outcome}")
        if ratio:
            by_laser.setdefault(record.get("laser_name") or "?", []).append(ratio)
    print()
    print("outcomes:", ", ".join(f"{k} {v}" for k, v in sorted(outcomes.items())))
    for laser, ratios in sorted(by_laser.items()):
        print(f"  {laser:16} n={len(ratios):3d}  new/old median {np.median(ratios):.2f} "
              f"(range {min(ratios):.2f}-{max(ratios):.2f})")


def apply(results: list[tuple[dict[str, Any], dict[str, Any] | None, str]]) -> None:
    import psycopg  # type: ignore

    from app.manual_lock_postgres import (
        TABLE_NAME,
        load_lock_result_postgres_config,
        validate_schema_name,
    )

    cfg = load_lock_result_postgres_config()
    schema = validate_schema_name(cfg.db_schema)
    sql = (
        f"UPDATE {schema}.{TABLE_NAME} SET characterization = %s::jsonb, "
        "slope_error_v_per_sweep_v = %s, discriminator_slope_v_per_mhz = %s, "
        "updated_at = NOW() "
        "WHERE lock_acquisition_id = %s::uuid "
        "AND characterization->>'version' = %s"
    )
    updated = 0
    with psycopg.connect(
        host=cfg.host, port=int(cfg.port), dbname=cfg.database, user=cfg.user,
        password=cfg.password, sslmode=cfg.sslmode,
        connect_timeout=max(1, int(round(cfg.connect_timeout_s))),
    ) as conn:
        with conn.cursor() as cur:
            for record, new, _outcome in results:
                if new is None:
                    continue
                cur.execute(sql, (
                    json.dumps(_json_safe(new)),
                    new.get("slope_error_v_per_sweep_v"),
                    new.get("discriminator_slope_v_per_mhz"),
                    record["lock_acquisition_id"],
                    str(FROM_VERSION),
                ))
                updated += cur.rowcount
        conn.commit()
    print(f"updated {updated} rows")


def _sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, (int, float)):
        return repr(float(value))
    return "'" + str(value).replace("'", "''") + "'"


def write_sql(results: list[tuple[dict[str, Any], dict[str, Any] | None, str]],
              path: Path, schema: str) -> int:
    """The same updates as --apply, as one SQL transaction (for psql)."""
    from app.manual_lock_postgres import TABLE_NAME, validate_schema_name

    s = validate_schema_name(schema)
    lines = ["BEGIN;"]
    count = 0
    for record, new, _outcome in results:
        if new is None:
            continue
        count += 1
        lines.append(
            f"UPDATE {s}.{TABLE_NAME} SET "
            f"characterization = {_sql_literal(json.dumps(_json_safe(new)))}::jsonb, "
            f"slope_error_v_per_sweep_v = {_sql_literal(new.get('slope_error_v_per_sweep_v'))}, "
            f"discriminator_slope_v_per_mhz = "
            f"{_sql_literal(new.get('discriminator_slope_v_per_mhz'))}, "
            "updated_at = NOW() "
            f"WHERE lock_acquisition_id = {_sql_literal(record['lock_acquisition_id'])}::uuid "
            f"AND characterization->>'version' = '{FROM_VERSION}';"
        )
    lines.append("COMMIT;")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--gateway", default="http://127.0.0.1:8000",
                        help="gateway base URL the records are read from")
    parser.add_argument("--apply", action="store_true",
                        help="write the upgrades to PostgreSQL (gateway host config)")
    parser.add_argument("--sql", type=Path,
                        help="write the updates to this file as one SQL transaction")
    parser.add_argument("--schema", default="linien", help="database schema (with --sql)")
    args = parser.parse_args()

    records = records_from_gateway(args.gateway)
    results = [(record, *recompute(record)) for record in records]
    report(results)
    if args.sql:
        count = write_sql(results, args.sql, args.schema)
        print(f"\nwrote {count} updates to {args.sql}")
    if args.apply:
        apply(results)
    else:
        print("\ndry run: nothing written")


if __name__ == "__main__":
    main()
