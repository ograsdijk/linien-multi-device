import { memo, useEffect, useState } from 'react';
import { Button, Group, Select, Stack, Switch, Text } from '@mantine/core';
import type { DeviceStatus, LockIndicatorConfig, LockIndicatorSnapshot } from '../types';
import { isIn2Only } from '../features/devices/fastInput';
import { toFiniteNumberOr, toRoundedIntOr } from '../utils/numberInput';
import { DeferredNumberInput } from './DeferredNumberInput';

const DEFAULT_LOCK_INDICATOR_CONFIG: LockIndicatorConfig = {
  enabled: true,
  bad_hold_s: 1.0,
  good_hold_s: 2.0,
  use_control: true,
  control_stuck_delta_counts: 0,
  control_stuck_time_s: 1.5,
  control_rail_threshold_v: 0.9,
  control_rail_hold_s: 1.0,
  use_error: true,
  error_mean_abs_max_v: 0.2,
  error_std_min_v: 0.001,
  error_std_max_v: 0.8,
  use_monitor: false,
  monitor_mode: 'locked_above',
  monitor_threshold_v: 0.0,
  monitor_source: 'monitor',
};

type LockIndicatorPanelProps = {
  config?: LockIndicatorConfig | null;
  saving?: boolean;
  error?: string | null;
  snapshot?: LockIndicatorSnapshot | null;
  onSaveConfig?: (config: LockIndicatorConfig) => Promise<void>;
  fastInput?: DeviceStatus['fast_input'];
};

export const LockIndicatorPanel = memo(function LockIndicatorPanel({
  config,
  saving,
  error,
  snapshot,
  onSaveConfig,
  fastInput,
}: LockIndicatorPanelProps) {
  const in2Only = isIn2Only(fastInput);
  const [draft, setDraft] = useState<LockIndicatorConfig>(
    config ?? DEFAULT_LOCK_INDICATOR_CONFIG
  );
  const [dirty, setDirty] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);
  const lockIndicatorState = snapshot?.state ?? 'unknown';
  const lockIndicatorReason =
    snapshot?.reasons && snapshot.reasons.length > 0 ? snapshot.reasons[0] : null;

  useEffect(() => {
    if (!config) return;
    // Don't let an incoming config broadcast (often our own save echoed back
    // over the websocket, or another client's update) clobber edits the user
    // is in the middle of making. `dirty` is read fresh each time `config`
    // changes, so it reflects whether the user was editing when this arrived.
    if (dirty) return;
    setDraft(config);
    setDirty(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [config]);

  const updateField = <K extends keyof LockIndicatorConfig>(name: K, value: LockIndicatorConfig[K]) => {
    setDraft((prev) => ({ ...prev, [name]: value }));
    setDirty(true);
  };

  const save = async () => {
    if (!onSaveConfig) return;
    setLocalError(null);
    try {
      await onSaveConfig(draft);
      setDirty(false);
    } catch (saveError) {
      setLocalError(
        saveError instanceof Error && saveError.message
          ? saveError.message
          : 'Failed to save lock-indicator settings.'
      );
    }
  };

  return (
    <Stack gap="xs">
      <Text size="xs" c="dimmed">
        state={lockIndicatorState}
        {lockIndicatorReason ? ` | reason=${lockIndicatorReason}` : ''}
      </Text>
      {snapshot?.metrics?.monitor_check_skipped ? (
        <Text size="xs" c="orange">
          Monitor check skipped: it reads chain B, but chain B is not demodulated (Demod B at DC,
          or {in2Only ? '"Chain B demodulates FAST IN 2" is off' : 'chain B not on FAST IN 1'}).
        </Text>
      ) : null}
      <Switch
        label="Enable lock indicator"
        checked={draft.enabled}
        onChange={(event) => updateField('enabled', event.currentTarget.checked)}
      />
      <Group grow>
        <DeferredNumberInput
          label="Bad hold (s)"
          value={draft.bad_hold_s}
          min={0.05}
          step={0.1}
          onCommit={(value) => updateField('bad_hold_s', toFiniteNumberOr(value, 1.0))}
        />
        <DeferredNumberInput
          label="Good hold (s)"
          value={draft.good_hold_s}
          min={0.05}
          step={0.1}
          onCommit={(value) => updateField('good_hold_s', toFiniteNumberOr(value, 2.0))}
        />
      </Group>
      <Switch
        label="Use control signal checks"
        checked={draft.use_control}
        onChange={(event) => updateField('use_control', event.currentTarget.checked)}
      />
      <Group grow>
        <DeferredNumberInput
          label="Control stuck Delta (counts)"
          value={draft.control_stuck_delta_counts}
          min={0}
          step={1}
          parseCommit={(value) => toRoundedIntOr(value, 0, 0)}
          onCommit={(value) =>
            updateField('control_stuck_delta_counts', value)
          }
          disabled={!draft.use_control}
        />
        <DeferredNumberInput
          label="Control stuck time (s)"
          value={draft.control_stuck_time_s}
          min={0.05}
          step={0.1}
          onCommit={(value) => updateField('control_stuck_time_s', toFiniteNumberOr(value, 1.5))}
          disabled={!draft.use_control}
        />
      </Group>
      <Group grow>
        <DeferredNumberInput
          label="Control rail threshold (V)"
          value={draft.control_rail_threshold_v}
          min={0}
          max={1.2}
          step={0.01}
          decimalScale={3}
          onCommit={(value) =>
            updateField('control_rail_threshold_v', toFiniteNumberOr(value, 0.9))
          }
          disabled={!draft.use_control}
        />
        <DeferredNumberInput
          label="Control rail hold (s)"
          value={draft.control_rail_hold_s}
          min={0.05}
          step={0.1}
          onCommit={(value) => updateField('control_rail_hold_s', toFiniteNumberOr(value, 1.0))}
          disabled={!draft.use_control}
        />
      </Group>
      <Switch
        label="Use error signal checks"
        checked={draft.use_error}
        onChange={(event) => updateField('use_error', event.currentTarget.checked)}
      />
      <Group grow>
        <DeferredNumberInput
          label="|Error mean| max (V)"
          value={draft.error_mean_abs_max_v}
          min={0}
          step={0.01}
          decimalScale={4}
          onCommit={(value) =>
            updateField('error_mean_abs_max_v', toFiniteNumberOr(value, 0.2))
          }
          disabled={!draft.use_error}
        />
        <DeferredNumberInput
          label="Error std min (V)"
          value={draft.error_std_min_v}
          min={0}
          step={0.001}
          decimalScale={4}
          onCommit={(value) =>
            updateField('error_std_min_v', toFiniteNumberOr(value, 0.001))
          }
          disabled={!draft.use_error}
        />
        <DeferredNumberInput
          label="Error std max (V)"
          value={draft.error_std_max_v}
          min={0}
          step={0.01}
          decimalScale={4}
          onCommit={(value) =>
            updateField('error_std_max_v', toFiniteNumberOr(value, 0.8))
          }
          disabled={!draft.use_error}
        />
      </Group>
      <Switch
        label="Use monitor checks"
        checked={draft.use_monitor}
        onChange={(event) => updateField('use_monitor', event.currentTarget.checked)}
      />
      <Select
        label="Monitor check reads"
        description={
          in2Only
            ? 'Chain B: chain B demodulated at a harmonic (e.g. 2f), with "Chain B demodulates FAST IN 2" on'
            : 'Chain B: chain B demodulated at a harmonic (e.g. 2f) on a 2f server with chain B on FAST IN 1'
        }
        data={[
          { value: 'monitor', label: 'Monitor signal' },
          { value: 'chain_b', label: 'Chain B (demodulated)' },
        ]}
        value={draft.monitor_source ?? 'monitor'}
        onChange={(value) =>
          updateField(
            'monitor_source',
            (value as LockIndicatorConfig['monitor_source']) ?? 'monitor'
          )
        }
        disabled={!draft.use_monitor}
      />
      <Group grow>
        <Select
          label="Monitor mode"
          data={[
            { value: 'locked_above', label: 'Locked above threshold' },
            { value: 'locked_below', label: 'Locked below threshold' },
          ]}
          value={draft.monitor_mode}
          onChange={(value) =>
            updateField('monitor_mode', (value as LockIndicatorConfig['monitor_mode']) ?? 'locked_above')
          }
          disabled={!draft.use_monitor}
        />
        <DeferredNumberInput
          label="Monitor threshold (V)"
          value={draft.monitor_threshold_v}
          step={0.01}
          decimalScale={4}
          onCommit={(value) =>
            updateField('monitor_threshold_v', toFiniteNumberOr(value, 0.0))
          }
          disabled={!draft.use_monitor}
        />
      </Group>
      <Button
        variant="light"
        color="orange"
        onClick={() => {
          save().catch(() => null);
        }}
        disabled={!onSaveConfig || !dirty}
        loading={Boolean(saving)}
      >
        Save lock-indicator settings
      </Button>
      {error ? (
        <Text size="xs" c="red">
          {error}
        </Text>
      ) : null}
      {localError ? (
        <Text size="xs" c="red">
          {localError}
        </Text>
      ) : null}
    </Stack>
  );
});
