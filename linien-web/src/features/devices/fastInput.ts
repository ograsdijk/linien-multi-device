import type { DeviceStatus } from '../../types';

/** Whether the board runs the special image that reads FAST IN 2 only. */
export const isIn2Only = (fastInput: DeviceStatus['fast_input']): boolean => fastInput === 'in2';

/** The connector chain A reads. FAST IN 1 unless the gateway says otherwise: an
 *  older gateway, or an unreadable server version, reports nothing. */
export const fastInputLabel = (fastInput: DeviceStatus['fast_input']): string =>
  isIn2Only(fastInput) ? 'FAST IN 2' : 'FAST IN 1';
