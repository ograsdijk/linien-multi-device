import { type DeviceStateEntry, useDeviceStateSlice } from '../state/deviceStatesStore';
import { isIn2Only } from '../features/devices/fastInput';

const selectIn2Only = (entry: DeviceStateEntry): boolean => isIn2Only(entry.status?.fast_input);

/** Marks a board whose image reads FAST IN 2 only; renders nothing for other boards. */
export function FastInputTag({ deviceKey }: { deviceKey: string }) {
  const in2Only = useDeviceStateSlice(deviceKey, selectIn2Only);
  if (!in2Only) return null;
  return (
    <div
      className="device-tag fast-input-tag"
      title="Special image: both chains read FAST IN 2. FAST IN 1 is not used."
    >
      IN2 only
    </div>
  );
}
