import { MantineProvider } from '@mantine/core';
import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, onTestFinished, vi } from 'vitest';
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

describe('lock indicator monitor source', () => {
  it('saves chain B as the monitor-check source', async () => {
    // jsdom has no scrollIntoView; Mantine's dropdown calls it on open.
    const original = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = vi.fn();
    onTestFinished(() => {
      Element.prototype.scrollIntoView = original;
    });
    const { LockIndicatorPanel } = await import('./LockIndicatorPanel');
    const onSaveConfig = vi.fn().mockResolvedValue(undefined);
    render(
      <MantineProvider>
        <LockIndicatorPanel onSaveConfig={onSaveConfig} />
      </MantineProvider>
    );
    fireEvent.click(screen.getByRole('switch', { name: 'Use monitor checks' }));
    fireEvent.click(screen.getByRole('textbox', { name: /Monitor check reads/ }));
    fireEvent.click(await screen.findByRole('option', { name: 'Chain B (demodulated)' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save lock-indicator settings' }));
    expect(onSaveConfig).toHaveBeenCalledWith(
      expect.objectContaining({ use_monitor: true, monitor_source: 'chain_b' })
    );
  });
});

describe('lock indicator skipped chain B check', () => {
  it('says when the chain B check is skipped', async () => {
    const { LockIndicatorPanel } = await import('./LockIndicatorPanel');
    render(
      <MantineProvider>
        <LockIndicatorPanel
          snapshot={{
            state: 'locked',
            reasons: [],
            metrics: { control_stuck_s: 0, control_rail_s: 0, monitor_check_skipped: true },
          }}
        />
      </MantineProvider>
    );
    expect(screen.getByText(/Monitor check skipped/)).toBeTruthy();
  });
});
