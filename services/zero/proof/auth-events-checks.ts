import assert from 'node:assert/strict';
import {parse} from '../node_modules/@rocicorp/zero/out/shared/src/valita.js';
import {downstreamSchema, type Downstream} from '../node_modules/@rocicorp/zero/out/zero-protocol/src/down.js';

/** Parse the pinned downstream protocol as Zero's own client does. */
export function decodeDownstream(raw: string): Downstream {
  return parse(JSON.parse(raw), downstreamSchema, 'passthrough');
}

/** Require comparison windows except for the focused socket experiment. */
export function windowCount(eventDriven: boolean, focus: string | undefined, configured: string | undefined): number {
  if (configured !== '0') return 3;
  assert.ok(eventDriven && focus === 'groups', 'normal comparison requires at least one window');
  return 0;
}

/** Check quiet candidate reads and successful baseline reads for both clients. */
export function assertWindow(calls: {user: string; status: number}[], eventDriven: boolean): void {
  if (eventDriven) {
    assert.equal(calls.length, 0, 'quiet clients must make no authorization reads');
    return;
  }
  for (const user of ['a', 'b']) {
    assert.ok(calls.some(/** Match successful authorization for this user. */ call => call.user === user && call.status === 200), `baseline window missed successful authorization for client ${user}`);
  }
}

/** Check the denied socket only after an allowed socket receives the write. */
export async function assertWithheldAfter(control: Promise<void>, received: () => boolean, message: string): Promise<void> {
  await control;
  assert.equal(received(), false, message);
}

/** Check both expired clients after an allowed client receives the same write. */
export async function assertExpiryWithheldAfter(control: Promise<void>, received: (() => boolean)[]): Promise<void> {
  /** Check each expired client's retained updates. */
  const anyReceived = (): boolean => {
    for (const check of received) if (check()) return true;
    return false;
  };
  await assertWithheldAfter(control, anyReceived, 'expired client received the write');
}
