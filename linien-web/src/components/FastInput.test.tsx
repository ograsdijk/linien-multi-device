import { MantineProvider } from '@mantine/core';
import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { deviceStatesStore } from '../state/deviceStatesStore';
import type { DeviceStatus } from '../types';
import { FastInputTag } from './FastInputTag';
import { GeneralPanel } from './GeneralPanel';
import { LockIndicatorPanel } from './LockIndicatorPanel';
import { ModSweepPanel } from './ModSweepPanel';

const wrap = (node: React.ReactNode) => render(<MantineProvider>{node}</MantineProvider>);

describe('FastInputTag', () => {
  const show = (key: string, status: Partial<DeviceStatus>) => {
    deviceStatesStore.updateDevice(key, (prev) => ({
      ...prev,
      status: { connected: true, connecting: false, ...status } as DeviceStatus,
    }));
    wrap(<FastInputTag deviceKey={key} />);
  };

  it('marks a board that reads FAST IN 2 only', () => {
    show('in2', { fast_input: 'in2' });
    expect(screen.getByText('IN2 only').title).toMatch(/FAST IN 1 is not used/);
  });

  it.each([
    ['a normal board', { fast_input: 'in1' as const }],
    ['an unreadable version', { fast_input: null }],
    ['an older gateway', {}],
  ])('shows nothing for %s', (name, status) => {
    show(name, status);
    expect(screen.queryByText('IN2 only')).toBeNull();
  });
});

describe('General panel on an IN2-only board', () => {
  const renderGeneral = (params: Record<string, unknown>) => {
    const onSetParam = vi.fn();
    wrap(<GeneralPanel params={params} onSetParam={onSetParam} fastInput="in2" />);
    return onSetParam;
  };
  const dualSwitch = () => screen.getByRole('switch', { name: /^Dual channel/ }) as HTMLInputElement;

  it('names FAST IN 2 on the chain B switch', () => {
    const onSetParam = renderGeneral({ fast_b_input_supported: true, fast_b_input: 0 });
    fireEvent.click(screen.getByRole('switch', { name: /Chain B demodulates FAST IN 2/ }));
    expect(onSetParam).toHaveBeenCalledWith('fast_b_input', 1, true);
    expect(screen.queryByText(/FAST IN 1/)).toBeNull();
  });

  it('does not let dual channel be turned on', () => {
    renderGeneral({ dual_channel: false });
    expect(dualSwitch().disabled).toBe(true);
    expect(screen.getByText(/both chains read FAST IN 2/)).toBeTruthy();
  });

  it('lets dual channel be turned off', () => {
    const onSetParam = renderGeneral({ dual_channel: true });
    expect(dualSwitch().disabled).toBe(false);
    fireEvent.click(dualSwitch());
    expect(onSetParam).toHaveBeenCalledWith('dual_channel', false, true);
  });
});

it('leaves dual channel alone on a normal board', () => {
  wrap(<GeneralPanel params={{ dual_channel: false }} onSetParam={vi.fn()} fastInput="in1" />);
  expect((screen.getByRole('switch', { name: /^Dual channel/ }) as HTMLInputElement).disabled).toBe(
    false
  );
  expect(screen.queryByText(/Not useful on this board/)).toBeNull();
});

it('names FAST IN 2 on the Demod B tab', () => {
  wrap(<ModSweepPanel params={{ fast_b_input: 1 }} onSetParam={vi.fn()} fastInput="in2" />);
  expect(screen.getByRole('tab', { name: 'Demod B (FAST IN 2)' })).toBeTruthy();
});

it('names FAST IN 2 in the lock indicator', () => {
  wrap(
    <LockIndicatorPanel
      fastInput="in2"
      snapshot={{
        state: 'locked',
        reasons: [],
        metrics: { control_stuck_s: 0, control_rail_s: 0, monitor_check_skipped: true },
      }}
    />
  );
  expect(screen.getByText(/Monitor check skipped/).textContent).toMatch(/FAST IN 2/);
  expect(screen.queryByText(/FAST IN 1/)).toBeNull();
});
