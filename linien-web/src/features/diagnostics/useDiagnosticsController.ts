import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../../api';
import type { BoardEvent, DiagnosticsBundle } from '../../types';

type UseDiagnosticsControllerArgs = {
  /** The device the modal is open for, or null when it is closed. */
  deviceKey: string | null;
  appendUiErrorLog: (
    source: string,
    code: string,
    message: string,
    deviceKey?: string
  ) => void;
};

const toErrorMessage = (error: unknown, fallback: string): string =>
  error instanceof Error && error.message ? error.message : fallback;

/**
 * State for the per-device diagnostics modal.
 *
 * The timeline loads as soon as the modal opens -- it is a cache read on the
 * gateway, so it costs nothing and is usually the first thing worth looking at.
 * Collecting the bundle is a dozen SSH commands and stays explicit.
 */
export const useDiagnosticsController = ({
  deviceKey,
  appendUiErrorLog,
}: UseDiagnosticsControllerArgs) => {
  const [events, setEvents] = useState<BoardEvent[]>([]);
  const [eventsLoading, setEventsLoading] = useState(false);
  const [bundle, setBundle] = useState<DiagnosticsBundle | null>(null);
  const [collecting, setCollecting] = useState(false);
  const [enabling, setEnabling] = useState(false);
  const [installingCapture, setInstallingCapture] = useState(false);
  const [clearing, setClearing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Which board the visible state belongs to. A collect is a dozen SSH
  // commands, so the operator can easily close the modal and open another
  // board before it resolves -- and rendering board A's dmesg and journal
  // under board B's title would be worse than showing nothing at all.
  // Clearing state on open is not enough: the in-flight promise still lands.
  const currentKeyRef = useRef<string | null>(deviceKey);
  currentKeyRef.current = deviceKey;

  // Both of these return the message they reported, or null. The clear
  // re-runs them and has a failure of its own to weigh against theirs.
  const loadEvents = useCallback(async (): Promise<string | null> => {
    if (!deviceKey) return null;
    setEventsLoading(true);
    try {
      const result = await api.getBoardEvents(deviceKey);
      if (currentKeyRef.current !== deviceKey) return null;
      setEvents(result.events ?? []);
      return null;
    } catch (err) {
      if (currentKeyRef.current !== deviceKey) return null;
      const message = toErrorMessage(err, 'Could not load the board timeline.');
      setError(message);
      return message;
    } finally {
      if (currentKeyRef.current === deviceKey) setEventsLoading(false);
    }
  }, [deviceKey]);

  // Reset on every open. Combined with the guard above, a modal opened for a
  // second board never shows the first board's bundle.
  //
  // The busy flags are reset here too, not just in the abandoned request's
  // `finally`: that branch deliberately does nothing once the key has moved
  // on, so without this the new board's buttons would spin forever waiting on
  // a request that belongs to the previous one.
  useEffect(() => {
    setBundle(null);
    setError(null);
    setEvents([]);
    setCollecting(false);
    setEnabling(false);
    setInstallingCapture(false);
    setClearing(false);
    if (deviceKey) void loadEvents();
  }, [deviceKey, loadEvents]);

  const collect = useCallback(async (): Promise<string | null> => {
    if (!deviceKey) return null;
    setCollecting(true);
    setError(null);
    try {
      const result = await api.collectDiagnostics(deviceKey);
      if (currentKeyRef.current !== deviceKey) return null;
      setBundle(result);
      // A bundle that came back `ok: false` still carries whatever was read
      // before the board stopped answering, so it is shown rather than
      // discarded -- with the reason alongside it.
      if (!result.ok && result.error) {
        setError(result.error);
        return result.error;
      }
      return null;
    } catch (err) {
      const message = toErrorMessage(err, 'Could not collect diagnostics.');
      // Logged whichever board is in front of the operator now: the failure
      // happened, and the log entry carries the key it happened to.
      appendUiErrorLog('board_diagnostics', 'diagnostics_collect_failed', message, deviceKey);
      if (currentKeyRef.current !== deviceKey) return null;
      setError(message);
      return message;
    } finally {
      if (currentKeyRef.current === deviceKey) setCollecting(false);
    }
  }, [appendUiErrorLog, deviceKey]);

  const clearResetCause = useCallback(async () => {
    if (!deviceKey) return;
    setClearing(true);
    setError(null);
    try {
      const result = await api.clearResetCause(deviceKey);
      if (currentKeyRef.current !== deviceKey) return;
      // A board whose bits refuse to clear reports `ok: false` rather than
      // throwing -- the write went out and was read back, it just did not
      // take. Saying nothing would leave the operator believing the next
      // reading starts from zero.
      //
      // Reported after the re-collect, not before: `collect` clears the error
      // on the way in, so a message set here would be wiped by it and the
      // operator would see only the same causes coming back unexplained.
      const failure = result.ok
        ? null
        : result.error || 'The reset-cause bits did not clear.';
      // Re-collect either way: the register now reads differently, and the
      // timeline has the pre-clear reading in it.
      const reread = await Promise.all([collect(), loadEvents()]);
      if (currentKeyRef.current !== deviceKey) return;
      // Everything that went wrong, not just the last thing to set it. A
      // board that stopped answering explains the stale bundle, and the clear
      // failure is the answer to what the operator actually asked for --
      // showing either one alone leaves the other looking fine.
      const problems = [failure, ...reread].filter(
        (message): message is string => Boolean(message)
      );
      if (problems.length > 0) setError(problems.join(' — '));
    } catch (err) {
      const message = toErrorMessage(err, 'Could not clear the reset causes.');
      appendUiErrorLog('board_diagnostics', 'reset_cause_clear_failed', message, deviceKey);
      if (currentKeyRef.current !== deviceKey) return;
      setError(message);
    } finally {
      if (currentKeyRef.current === deviceKey) setClearing(false);
    }
  }, [appendUiErrorLog, collect, deviceKey, loadEvents]);

  const enablePersistentLog = useCallback(async () => {
    if (!deviceKey) return;
    setEnabling(true);
    setError(null);
    try {
      await api.enablePersistentLog(deviceKey);
      if (currentKeyRef.current !== deviceKey) return;
      // Re-collect so the panel stops offering an action that has been taken,
      // and reload the timeline, which now has one more entry.
      await Promise.all([collect(), loadEvents()]);
    } catch (err) {
      const message = toErrorMessage(err, 'Could not enable persistent logging.');
      appendUiErrorLog('board_diagnostics', 'persistent_log_failed', message, deviceKey);
      if (currentKeyRef.current !== deviceKey) return;
      setError(message);
    } finally {
      if (currentKeyRef.current === deviceKey) setEnabling(false);
    }
  }, [appendUiErrorLog, collect, deviceKey, loadEvents]);

  const installStuckCapture = useCallback(async () => {
    if (!deviceKey) return;
    setInstallingCapture(true);
    setError(null);
    try {
      await api.installStuckCapture(deviceKey);
      if (currentKeyRef.current !== deviceKey) return;
      // Same as enabling persistent logs: re-collect so the button goes away,
      // and reload the timeline, which now records the install.
      await Promise.all([collect(), loadEvents()]);
    } catch (err) {
      const message = toErrorMessage(err, 'Could not install the stuck-thread capture.');
      appendUiErrorLog('board_diagnostics', 'stuck_capture_failed', message, deviceKey);
      if (currentKeyRef.current !== deviceKey) return;
      setError(message);
    } finally {
      if (currentKeyRef.current === deviceKey) setInstallingCapture(false);
    }
  }, [appendUiErrorLog, collect, deviceKey, loadEvents]);

  return {
    events,
    eventsLoading,
    bundle,
    collecting,
    enabling,
    installingCapture,
    clearing,
    error,
    collect,
    enablePersistentLog,
    installStuckCapture,
    clearResetCause,
    reloadEvents: loadEvents,
  };
};
