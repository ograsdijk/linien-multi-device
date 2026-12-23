import { memo } from 'react';
import { Group, Select, Slider, Stack, Switch, Text } from '@mantine/core';
import { isIn2Only } from '../features/devices/fastInput';
import type { DeviceStatus } from '../types';
import { DeferredNumberInput } from './DeferredNumberInput';

const ANALOG_OUT_V = 1.8 / ((2 ** 15) - 1);

const CHANNEL_OPTIONS = [
  { value: '0', label: 'FAST OUT 1' },
  { value: '1', label: 'FAST OUT 2' },
  { value: '2', label: 'ANALOG OUT 0' },
];

const MOD_CHANNEL_OPTIONS = [
  { value: '0', label: 'FAST OUT 1' },
  { value: '1', label: 'FAST OUT 2' },
];

const SLOW_CONTROL_OPTIONS = [
  ...CHANNEL_OPTIONS,
  { value: '3', label: 'Disabled' },
];

type GeneralPanelProps = {
  params: Record<string, any>;
  onSetParam: (name: string, value: any, writeRegisters?: boolean) => void;
  fastInput?: DeviceStatus['fast_input'];
};

export const GeneralPanel = memo(function GeneralPanel({
  params,
  onSetParam,
  fastInput,
}: GeneralPanelProps) {
  const dual = Boolean(params.dual_channel);
  const in2Only = isIn2Only(fastInput);
  // 2f gateware only (linien-server 2.1.0+2f): chain B can read chain A's input.
  const fastBSupported = Boolean(params.fast_b_input_supported);
  const fastBInput = Number(params.fast_b_input ?? 0) === 1;
  const pidOnly = Boolean(params.pid_only_mode);
  const rawChannelMix = typeof params.channel_mixing === 'number' ? params.channel_mixing : 0;
  const channelMix = Math.max(-128, Math.min(127, Math.round(rawChannelMix)));

  return (
    <Stack gap="md">
      <Switch
        label="PID-only mode"
        checked={pidOnly}
        onChange={(event) => onSetParam('pid_only_mode', event.currentTarget.checked, true)}
      />
      <Switch
        label="Dual channel"
        // Both chains read FAST IN 2 on this image, so there is no second input to
        // mix in. Turning it off stays possible.
        description={
          in2Only ? 'Not useful on this board: both chains read FAST IN 2.' : undefined
        }
        disabled={in2Only && !dual}
        checked={dual}
        onChange={(event) => onSetParam('dual_channel', event.currentTarget.checked, true)}
      />
      {fastBSupported && (
        <Switch
          label={
            in2Only
              ? 'Chain B demodulates FAST IN 2 (2f or DC level)'
              : 'Chain B reads FAST IN 1 (2f or DC level)'
          }
          description={
            dual
              ? 'Not available in dual-channel mode.'
              : in2Only
                ? 'On: chain B demodulates FAST IN 2, like chain A (e.g. at 2f, or DC for the photodiode level), without adding to the error signal. Off: chain B is the raw FAST IN 2 level, shown as the monitor.'
                : 'Chain B demodulates the same input as chain A (e.g. at 2f, or DC for the photodiode level) without adding to the error signal.'
          }
          checked={fastBInput}
          disabled={dual}
          onChange={(event) => onSetParam('fast_b_input', event.currentTarget.checked ? 1 : 0, true)}
        />
      )}
      <div>
        <Text size="sm" fw={500} mb={6}>
          Channel mixing
        </Text>
        <Slider
          min={-128}
          max={127}
          value={channelMix}
          onChange={(value) => onSetParam('channel_mixing', value, true)}
          disabled={!dual}
        />
      </div>
      <Group grow>
        <Select
          label="Mod channel"
          data={MOD_CHANNEL_OPTIONS}
          value={String(params.mod_channel ?? 0)}
          onChange={(value) => onSetParam('mod_channel', Number(value), true)}
        />
        <Select
          label="Control channel"
          data={MOD_CHANNEL_OPTIONS}
          value={String(params.control_channel ?? 0)}
          onChange={(value) => onSetParam('control_channel', Number(value), true)}
        />
      </Group>
      <Group grow>
        <Select
          label="Sweep channel"
          data={CHANNEL_OPTIONS}
          value={String(params.sweep_channel ?? 1)}
          onChange={(value) => onSetParam('sweep_channel', Number(value), true)}
        />
        <Select
          label="Slow control channel"
          data={SLOW_CONTROL_OPTIONS}
          value={String(params.pid_on_slow_enabled ? params.slow_control_channel ?? 2 : 3)}
          onChange={(value) => {
            if (value == null) return;
            const num = Number(value);
            if (num > 2) {
              onSetParam('pid_on_slow_enabled', 0, true);
              return;
            }
            onSetParam('slow_control_channel', num, false);
            onSetParam('pid_on_slow_enabled', 1, true);
          }}
        />
      </Group>
      <Group grow>
        <Switch
          label="Invert Fast Out 1"
          checked={Boolean(params.polarity_fast_out1)}
          onChange={(event) => onSetParam('polarity_fast_out1', event.currentTarget.checked, true)}
        />
        <Switch
          label="Invert Fast Out 2"
          checked={Boolean(params.polarity_fast_out2)}
          onChange={(event) => onSetParam('polarity_fast_out2', event.currentTarget.checked, true)}
        />
      </Group>
      <Switch
        label="Invert Analog Out 0"
        checked={Boolean(params.polarity_analog_out0)}
        onChange={(event) => onSetParam('polarity_analog_out0', event.currentTarget.checked, true)}
      />
      <Group grow>
        <DeferredNumberInput
          label="Analog out 1 (V)"
          value={(params.analog_out_1 ?? 0) * ANALOG_OUT_V}
          onCommit={(value) => onSetParam('analog_out_1', Math.round(Number(value) / ANALOG_OUT_V), true)}
        />
        <DeferredNumberInput
          label="Analog out 2 (V)"
          value={(params.analog_out_2 ?? 0) * ANALOG_OUT_V}
          onCommit={(value) => onSetParam('analog_out_2', Math.round(Number(value) / ANALOG_OUT_V), true)}
        />
      </Group>
      <DeferredNumberInput
        label="Analog out 3 (V)"
        value={(params.analog_out_3 ?? 0) * ANALOG_OUT_V}
        onCommit={(value) => onSetParam('analog_out_3', Math.round(Number(value) / ANALOG_OUT_V), true)}
      />
    </Stack>
  );
});
