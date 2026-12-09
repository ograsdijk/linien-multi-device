import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { api } from '../../api';
import type { DiagnosticsBundle } from '../../types';
import { useDiagnosticsController } from './useDiagnosticsController';

const bundle = (overrides: Partial<DiagnosticsBundle> = {}): DiagnosticsBundle => ({
  ok: true,
  error: null,
  collected_at: 1_700_000_000,
  sections: [
    { name: 'kernel', title: 'Kernel', command: 'dmesg', output: 'boot', error: null },
  ],
  persistent_journal: true,
  ...overrides,
});

const setup = (deviceKey: string | null = 'dev-1') => {
  const appendUiErrorLog = vi.fn();
  const hook = renderHook(() =>
    useDiagnosticsController({ deviceKey, appendUiErrorLog })
  );
  return { hook, appendUiErrorLog };
};

beforeEach(() => {
  vi.restoreAllMocks();
  vi.spyOn(api, 'getBoardEvents').mockResolvedValue({ events: [] });
});

it('loads the timeline as soon as the modal opens', async () => {
  vi.spyOn(api, 'getBoardEvents').mockResolvedValue({
    events: [
      {
        ts: 1,
        device_key: 'dev-1',
        kind: 'reboot_detected',
        detail: 'The board restarted.',
      },
    ],
  });
  const { hook } = setup();

  await waitFor(() => expect(hook.result.current.events).toHaveLength(1));
  expect(api.getBoardEvents).toHaveBeenCalledWith('dev-1');
});

it('does not touch the gateway while the modal is closed', async () => {
  setup(null);

  expect(api.getBoardEvents).not.toHaveBeenCalled();
});

it('collects the bundle only when asked', async () => {
  const collect = vi.spyOn(api, 'collectDiagnostics').mockResolvedValue(bundle());
  const { hook } = setup();
  await waitFor(() => expect(api.getBoardEvents).toHaveBeenCalled());

  expect(collect).not.toHaveBeenCalled();

  await act(async () => {
    await hook.result.current.collect();
  });

  expect(collect).toHaveBeenCalledWith('dev-1');
  expect(hook.result.current.bundle?.sections[0].output).toBe('boot');
});

it('keeps a partial bundle from a board that stopped answering', async () => {
  // The sections collected before the board went away are the whole point.
  vi.spyOn(api, 'collectDiagnostics').mockResolvedValue(
    bundle({ ok: false, error: 'no route to host', persistent_journal: null })
  );
  const { hook } = setup();

  await act(async () => {
    await hook.result.current.collect();
  });

  expect(hook.result.current.bundle?.sections).toHaveLength(1);
  expect(hook.result.current.error).toBe('no route to host');
});

it('reports a failed collect as an error and a log entry', async () => {
  vi.spyOn(api, 'collectDiagnostics').mockRejectedValue(new Error('gateway down'));
  const { hook, appendUiErrorLog } = setup();

  await act(async () => {
    await hook.result.current.collect();
  });

  expect(hook.result.current.error).toBe('gateway down');
  expect(appendUiErrorLog).toHaveBeenCalledWith(
    'board_diagnostics',
    'diagnostics_collect_failed',
    'gateway down',
    'dev-1'
  );
});

it('re-collects after enabling persistent logs', async () => {
  // Otherwise the panel keeps offering an action that has already been taken.
  vi.spyOn(api, 'enablePersistentLog').mockResolvedValue({
    ok: true,
    persistent_journal: true,
  });
  const collect = vi.spyOn(api, 'collectDiagnostics').mockResolvedValue(bundle());
  const { hook } = setup();

  await act(async () => {
    await hook.result.current.enablePersistentLog();
  });

  expect(collect).toHaveBeenCalledWith('dev-1');
  expect(hook.result.current.bundle?.persistent_journal).toBe(true);
});

it('reports a failure to enable persistent logs', async () => {
  vi.spyOn(api, 'enablePersistentLog').mockRejectedValue(
    new Error('journald would not restart')
  );
  const { hook, appendUiErrorLog } = setup();

  await act(async () => {
    await hook.result.current.enablePersistentLog();
  });

  expect(hook.result.current.error).toBe('journald would not restart');
  expect(appendUiErrorLog).toHaveBeenCalledWith(
    'board_diagnostics',
    'persistent_log_failed',
    'journald would not restart',
    'dev-1'
  );
});

it('clears a previous board’s bundle when reopened for another', async () => {
  vi.spyOn(api, 'collectDiagnostics').mockResolvedValue(bundle());
  const appendUiErrorLog = vi.fn();
  const hook = renderHook(
    ({ deviceKey }) => useDiagnosticsController({ deviceKey, appendUiErrorLog }),
    { initialProps: { deviceKey: 'dev-1' as string | null } }
  );

  await act(async () => {
    await hook.result.current.collect();
  });
  expect(hook.result.current.bundle).not.toBeNull();

  act(() => {
    hook.rerender({ deviceKey: 'dev-2' });
  });

  expect(hook.result.current.bundle).toBeNull();
});

it('never renders one board’s bundle under another board’s title', async () => {
  // A collect is a dozen SSH commands. Closing the modal and opening a second
  // board before it resolves must not paint board A's dmesg and journal under
  // board B -- clearing state on open is not enough, the promise still lands.
  let release!: (value: DiagnosticsBundle) => void;
  vi.spyOn(api, 'collectDiagnostics').mockReturnValue(
    new Promise((resolve) => {
      release = resolve;
    })
  );
  const appendUiErrorLog = vi.fn();
  const hook = renderHook(
    ({ deviceKey }) => useDiagnosticsController({ deviceKey, appendUiErrorLog }),
    { initialProps: { deviceKey: 'dev-1' as string | null } }
  );

  let pending!: Promise<string | null>;
  act(() => {
    pending = hook.result.current.collect();
  });

  act(() => {
    hook.rerender({ deviceKey: 'dev-2' });
  });

  await act(async () => {
    release(bundle());
    await pending;
  });

  expect(hook.result.current.bundle).toBeNull();
  expect(hook.result.current.collecting).toBe(false);
});


it('keeps saying the bits did not clear after the re-collect', async () => {
  // The re-collect resets the error on its way in, so a failure reported
  // before it would vanish and leave the operator watching the same causes
  // come back with no explanation.
  vi.spyOn(api, 'clearResetCause').mockResolvedValue({
    ok: false,
    error: 'the bits did not clear',
  });
  vi.spyOn(api, 'collectDiagnostics').mockResolvedValue(bundle());
  const { hook } = setup();

  await act(async () => {
    await hook.result.current.clearResetCause();
  });

  expect(hook.result.current.error).toBe('the bits did not clear');
});

it('reports the board going away as well as the bits not clearing', async () => {
  // Showing only the clear failure would leave the operator staring at a
  // stale bundle with nothing to say the board had stopped answering.
  vi.spyOn(api, 'clearResetCause').mockResolvedValue({
    ok: false,
    error: 'the bits did not clear',
  });
  vi.spyOn(api, 'collectDiagnostics').mockRejectedValue(new Error('no route to host'));
  const { hook } = setup();

  await act(async () => {
    await hook.result.current.clearResetCause();
  });

  expect(hook.result.current.error).toContain('the bits did not clear');
  expect(hook.result.current.error).toContain('no route to host');
});

it('installs the stuck-thread capture and re-collects so the button goes away', async () => {
  const install = vi.spyOn(api, 'installStuckCapture').mockResolvedValue({
    ok: true,
    installed: true,
    report_dir: '/var/log/linien-stuck',
  });
  const collect = vi.spyOn(api, 'collectDiagnostics').mockResolvedValue(
    bundle({ stuck_capture: { installed: true, reports: 0, latest: null } })
  );
  const { hook } = setup();

  await act(async () => {
    await hook.result.current.installStuckCapture();
  });

  expect(install).toHaveBeenCalledWith('dev-1');
  expect(collect).toHaveBeenCalledWith('dev-1');
  expect(hook.result.current.bundle?.stuck_capture?.installed).toBe(true);
  expect(hook.result.current.installingCapture).toBe(false);
});

it('reports a failure to install the stuck-thread capture', async () => {
  vi.spyOn(api, 'installStuckCapture').mockRejectedValue(new Error('timer is inactive'));
  const { hook, appendUiErrorLog } = setup();

  await act(async () => {
    await hook.result.current.installStuckCapture();
  });

  expect(hook.result.current.error).toBe('timer is inactive');
  expect(appendUiErrorLog).toHaveBeenCalledWith(
    'board_diagnostics',
    'stuck_capture_failed',
    'timer is inactive',
    'dev-1'
  );
});
