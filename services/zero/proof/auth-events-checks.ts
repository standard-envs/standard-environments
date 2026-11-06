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

/** Check a denied wire after the allowed send and denied socket both finish. */
export async function assertWithheldAfterBoth(control: Promise<void>, closed: Promise<void>, received: () => boolean, message: string): Promise<void> {
  await Promise.all([control, closed]);
  assert.equal(received(), false, message);
}

/** Require the observed disablement to precede the token deadline. */
export function assertBeforeDeadline(deadline: number, now: number): void {
  assert.ok(now < deadline, 'disablement witness reached its expiry deadline');
}

/** Require an open, unexpired socket before disabling its identity. */
export function assertOpenBeforeDeadline(closed: boolean, deadline: number, now: number): void {
  assert.equal(closed, false, 'disablement witness was already closed');
  assertBeforeDeadline(deadline, now);
}

/** Require the socket close event within one second after expiry. */
export function assertExpiryCloseTiming(expiresAt: number, closedAt: number): number {
  const lateMs = closedAt - expiresAt;
  assert.ok(lateMs >= 0 && lateMs < 1000, `shared-group close arrived ${lateMs}ms late`);
  return lateMs;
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
