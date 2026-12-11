import {
  Accordion,
  Alert,
  Badge,
  Button,
  Code,
  Group,
  Loader,
  Modal,
  ScrollArea,
  Stack,
  Text,
} from '@mantine/core';
import type { Device, DeviceStatus } from '../types';
import { resolveConnectionDisplay } from '../features/connection/connectionState';
import {
  countReboots,
  formatEventTime,
  resolveBoardEventDisplay,
} from '../features/diagnostics/boardEventDisplay';
import { useDiagnosticsController } from '../features/diagnostics/useDiagnosticsController';

type DiagnosticsModalProps = {
  device: Device | null;
  status?: DeviceStatus | null;
  onClose: () => void;
  appendUiErrorLog: (
    source: string,
    code: string,
    message: string,
    deviceKey?: string
  ) => void;
};

const TONE_COLOR = {
  red: 'red',
  amber: 'yellow',
  green: 'green',
  dimmed: 'gray',
} as const;

export function DiagnosticsModal({
  device,
  status,
  onClose,
  appendUiErrorLog,
}: DiagnosticsModalProps) {
  const {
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
  } = useDiagnosticsController({ deviceKey: device?.key ?? null, appendUiErrorLog });

  const connectionDisplay = resolveConnectionDisplay(status);
  const reboots = countReboots(events);
  // Only offer the action once we know it is needed. Offering it on `null`
  // would mean nagging about a board whose state we could not read.
  const offerPersistentLog = bundle?.persistent_journal === false;
  // Same rule: offered only when the bundle says it is not running.
  const stuckCapture = bundle?.stuck_capture ?? null;
  const offerStuckCapture = stuckCapture?.installed === false;

  return (
    <Modal
      opened={device !== null}
      onClose={onClose}
      title={`Diagnostics — ${device?.name || device?.key || ''}`}
      size="clamp(48rem, 90vw, 88rem)"
      centered
      zIndex={430}
    >
      <Stack gap="md">
        {connectionDisplay.show ? (
          <Alert color={TONE_COLOR[connectionDisplay.color] ?? 'gray'} variant="light">
            {connectionDisplay.tooltip}
          </Alert>
        ) : null}

        {error ? (
          <Alert color="red" variant="light" title="Diagnostics">
            {/* A failed "enable persistent logging" carries the board's own
                account of why, over several lines. Without pre-wrap the
                browser folds it into one unreadable paragraph. */}
            <Text size="sm" style={{ whiteSpace: 'pre-wrap' }}>
              {error}
            </Text>
          </Alert>
        ) : null}

        <Group gap="xs" align="center">
          <Button size="xs" loading={collecting} onClick={() => void collect()}>
            Collect diagnostics
          </Button>
          {offerPersistentLog ? (
            <Button
              size="xs"
              color="orange"
              variant="light"
              loading={enabling}
              onClick={() => void enablePersistentLog()}
            >
              Enable persistent logs
            </Button>
          ) : null}
          {bundle?.persistent_journal === true ? (
            <Badge color="green" variant="light">
              Logs survive a reboot
            </Badge>
          ) : null}
          {offerStuckCapture ? (
            <Button
              size="xs"
              color="orange"
              variant="light"
              loading={installingCapture}
              onClick={() => void installStuckCapture()}
            >
              Capture stuck threads
            </Button>
          ) : null}
          {stuckCapture?.installed && stuckCapture.last_run_ok === false ? (
            // A failing script leaves no report either, so without this it
            // would read as "nothing stuck".
            <Badge color="orange" variant="light" title={stuckCapture.last_run_at ?? undefined}>
              Stuck-thread capture failing ({stuckCapture.last_run_result ?? 'unknown'})
            </Badge>
          ) : null}
          {stuckCapture?.installed && stuckCapture.last_run_ok !== false ? (
            <Badge color={stuckCapture.reports > 0 ? 'red' : 'green'} variant="light">
              {stuckCapture.reports > 0
                ? `${stuckCapture.reports} stuck-thread report${stuckCapture.reports === 1 ? '' : 's'}`
                : 'Watching for stuck threads'}
            </Badge>
          ) : null}
          {reboots > 0 ? (
            <Badge color="red" variant="light">
              {reboots} reboot{reboots === 1 ? '' : 's'} recorded
            </Badge>
          ) : null}
        </Group>

        {bundle?.reboot_status ? (
          // "Recorded", not "last reset": the bits accumulate and carry no
          // timestamp. A watchdog timeout is the one worth colouring, because
          // it means the software stopped answering rather than someone
          // restarting the board.
          <Alert
            color={bundle.reboot_status.watchdog ? 'red' : 'blue'}
            variant="light"
            title={
              bundle.reboot_status.watchdog
                ? 'A watchdog timeout is recorded'
                : bundle.reboot_status.causes.length === 0
                  ? 'No reset cause recorded'
                  : 'Reset causes recorded'
            }
          >
            <Stack gap="xs" align="flex-start">
              <Text size="sm">{bundle.reboot_status.description}</Text>
              {bundle.reboot_status.causes.length > 0 ? (
                <Button
                  size="xs"
                  variant="light"
                  color="gray"
                  loading={clearing}
                  onClick={() => void clearResetCause()}
                >
                  Clear recorded causes
                </Button>
              ) : null}
            </Stack>
          </Alert>
        ) : null}

        {offerPersistentLog ? (
          <Alert color="yellow" variant="light" title="This board keeps no logs">
            Its journal lives in RAM, so the next reset will again take the
            explanation with it. Enabling persistent logs writes a capped 512 MB
            journal to the SD card, which is what makes the previous boot&rsquo;s log
            readable after a crash.
          </Alert>
        ) : null}

        <Stack gap="xs">
          <Group gap="xs" align="center">
            <Text fw={600} size="sm">
              Timeline
            </Text>
            {eventsLoading ? <Loader size="xs" /> : null}
          </Group>
          {events.length === 0 && !eventsLoading ? (
            <Text size="sm" c="dimmed">
              Nothing recorded for this board yet.
            </Text>
          ) : (
            <ScrollArea.Autosize mah={220}>
              <Stack gap={4}>
                {events.map((event, index) => {
                  const display = resolveBoardEventDisplay(event);
                  return (
                    <Group key={`${event.ts}-${index}`} gap="xs" wrap="nowrap" align="flex-start">
                      <Text size="xs" c="dimmed" style={{ whiteSpace: 'nowrap' }}>
                        {formatEventTime(event.ts)}
                      </Text>
                      <Badge size="xs" color={TONE_COLOR[display.tone]} variant="light">
                        {display.label}
                      </Badge>
                      <Text size="xs">{event.detail}</Text>
                    </Group>
                  );
                })}
              </Stack>
            </ScrollArea.Autosize>
          )}
        </Stack>

        {bundle ? (
          <Stack gap="xs">
            <Text fw={600} size="sm">
              Collected {formatEventTime(bundle.collected_at)}
            </Text>
            <Accordion variant="contained" multiple>
              {bundle.sections.map((section) => (
                <Accordion.Item key={section.name} value={section.name}>
                  <Accordion.Control>
                    <Group gap="xs">
                      <Text size="sm">{section.title}</Text>
                      {section.error ? (
                        <Badge size="xs" color="yellow" variant="light">
                          {section.error.slice(0, 60)}
                        </Badge>
                      ) : null}
                      {!section.error && !section.output ? (
                        <Badge size="xs" color="gray" variant="light">
                          empty
                        </Badge>
                      ) : null}
                    </Group>
                  </Accordion.Control>
                  <Accordion.Panel>
                    <Stack gap={4}>
                      <Text size="xs" c="dimmed">
                        <Code>{section.command}</Code>
                      </Text>
                      <ScrollArea.Autosize mah={320}>
                        <Code block style={{ whiteSpace: 'pre-wrap' }}>
                          {section.output || '(no output)'}
                        </Code>
                      </ScrollArea.Autosize>
                    </Stack>
                  </Accordion.Panel>
                </Accordion.Item>
              ))}
            </Accordion>
          </Stack>
        ) : null}
      </Stack>
    </Modal>
  );
}
