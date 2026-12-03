import { MantineProvider } from '@mantine/core';
import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { GeneralPanel } from './GeneralPanel';
import { ModSweepPanel } from './ModSweepPanel';
import { seriesLabel } from './plotShared';

const renderGeneral = (params: Record<string, unknown>, onSetParam = vi.fn()) => {
  render(
    <MantineProvider>
      <GeneralPanel params={params} onSetParam={onSetParam} />
    </MantineProvider>
  );
  return onSetParam;
};

const renderModSweep = (params: Record<string, unknown>) =>
  render(
    <MantineProvider>
      <ModSweepPanel
        params={{ modulation_frequency: 0x10000000 / 8, modulation_amplitude: 1000, ...params }}
        onSetParam={vi.fn()}
      />
    </MantineProvider>
  );

describe('chain B switch (General panel)', () => {
  it('is hidden on stock gateware', () => {
    renderGeneral({ dual_channel: false });
    expect(screen.queryByRole('switch', { name: /Chain B reads FAST IN 1/ })).toBeNull();
  });

  it('sets fast_b_input on 2f gateware', () => {
    const onSetParam = renderGeneral({ fast_b_input_supported: true, fast_b_input: 0 });
    fireEvent.click(screen.getByRole('switch', { name: /Chain B reads FAST IN 1/ }));
    expect(onSetParam).toHaveBeenCalledWith('fast_b_input', 1, true);
  });

  it('is disabled in dual-channel mode', () => {
    renderGeneral({ fast_b_input_supported: true, dual_channel: true });
    expect((screen.getByRole('switch', { name: /Chain B reads FAST IN 1/ }) as HTMLInputElement).disabled).toBe(true);
  });
});

describe('Demod B tab', () => {
  it('stays disabled with stock routing', () => {
    renderModSweep({ dual_channel: false, fast_b_input: 0 });
    expect((screen.getByRole('tab', { name: 'Demod B' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('opens for chain B on FAST IN 1', () => {
    renderModSweep({ dual_channel: false, fast_b_input: 1 });
    expect((screen.getByRole('tab', { name: 'Demod B (FAST IN 1)' }) as HTMLButtonElement).disabled).toBe(false);
  });
});

describe('seriesLabel', () => {
  it('keeps the stock labels without chain B', () => {
    expect(seriesLabel('monitor_signal', null)).toBe('monitor');
    expect(seriesLabel('chain_b_signal', undefined)).toBe('chain B');
  });

  it('marks the DC level as the monitor', () => {
    expect(seriesLabel('monitor_signal', 0)).toBe('monitor (DC)');
    expect(seriesLabel('monitor_signal_history', 0)).toBe('monitor history (DC)');
  });

  it('names the demodulation harmonic', () => {
    expect(seriesLabel('chain_b_signal', 2)).toBe('chain B (2f)');
    expect(seriesLabel('monitor_signal', 2)).toBe('monitor');
  });
});
