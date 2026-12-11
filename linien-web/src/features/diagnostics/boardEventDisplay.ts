import type { BoardEvent, BoardEventKind } from '../../types';

export type EventTone = 'red' | 'amber' | 'green' | 'dimmed';

type EventDisplay = { label: string; tone: EventTone };

const BY_KIND: Record<BoardEventKind, EventDisplay> = {
  reboot_detected: { label: 'Rebooted', tone: 'red' },
  reboot_requested: { label: 'Rebooted (requested)', tone: 'dimmed' },
  disconnected: { label: 'Connection lost', tone: 'red' },
  diagnosis: { label: 'Diagnosis', tone: 'amber' },
  telemetry_offline: { label: 'Telemetry lost', tone: 'amber' },
  telemetry_recovered: { label: 'Telemetry back', tone: 'green' },
  persistent_log_enabled: { label: 'Persistent logs on', tone: 'green' },
  reset_cause_cleared: { label: 'Reset causes cleared', tone: 'dimmed' },
  stuck_capture_installed: { label: 'Stuck-thread capture on', tone: 'green' },
  stuck_capture_removed: { label: 'Stuck-thread capture off', tone: 'dimmed' },
  storage_stalled: { label: 'SD card stalled', tone: 'red' },
  storage_recovered: { label: 'SD card writing again', tone: 'green' },
  stuck_threads: { label: 'Threads stuck', tone: 'amber' },
  journal_stopped: { label: 'Journal stopped', tone: 'red' },
  journal_resumed: { label: 'Journal writing again', tone: 'green' },
};

export const resolveBoardEventDisplay = (event: BoardEvent): EventDisplay =>
  BY_KIND[event.kind] ?? { label: event.kind, tone: 'dimmed' };

/**
 * How many times the board restarted *on its own* within the retained window.
 *
 * The headline number: a board that rebooted once overnight is a different
 * problem from one that rebooted eleven times, and the raw list buries that.
 *
 * Operator-requested reboots are excluded deliberately. They are still shown
 * on the timeline, but counting them would turn a badge that means "this board
 * is unstable" into one that means "you used the Reboot button", which is the
 * opposite of a signal.
 */
export const countReboots = (events: BoardEvent[]): number =>
  events.filter((event) => event.kind === 'reboot_detected').length;

export const formatEventTime = (ts: number): string => {
  const date = new Date(ts * 1000);
  if (Number.isNaN(date.getTime())) return '';
  return date.toLocaleString();
};
