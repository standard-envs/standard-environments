import assert from 'node:assert/strict';
import test from 'node:test';
import {assertExpiryWithheldAfter, assertWindow, assertWithheldAfter, decodeDownstream, windowCount} from '../proof/auth-events-checks.ts';

/** Check the comparison prerequisites for both modes. */
function verifyComparisonWindows() {
  assert.throws(() => windowCount(false, undefined, '0'), /requires.*window/);
  assert.throws(() => windowCount(true, undefined, '0'), /requires.*window/);
  assert.equal(windowCount(true, 'groups', '0'), 0);
  assert.equal(windowCount(false, undefined, undefined), 3);
  assert.throws(() => assertWindow([], false), /client a/);
  assert.throws(() => assertWindow([{user: 'a', status: 200}], false), /client b/);
  assert.throws(() => assertWindow([{user: 'a', status: 503}, {user: 'b', status: 200}], false), /client a/);
  assert.doesNotThrow(() => assertWindow([{user: 'a', status: 200}, {user: 'b', status: 200}], false));
  assert.throws(() => assertWindow([{user: 'a', status: 200}], true), /no authorization reads/);
}
test('normal comparisons require windows and successful baseline reads from both clients', verifyComparisonWindows);

/** Reject invalid downstream message shapes. */
function verifyDownstreamSchema() {
  assert.deepEqual(decodeDownstream('["pokeStart",{"pokeID":"p","baseCookie":null}]'),
    ['pokeStart', {pokeID: 'p', baseCookie: null}]);
  assert.throws(() => decodeDownstream('["pokeStart",{"pokeID":"p","cookie":"wrong"}]'));
  assert.throws(() => decodeDownstream('["pokeEnd",{"pokeID":"p","baseCookie":null}]'));
}
test('raw socket messages use the pinned tagged protocol schema', verifyDownstreamSchema);

/** Hold the control and expose a leak before releasing it. */
async function verifyWithholdingOrder() {
  let release!: () => void;
  const control = new Promise<void>(done => {release = done;});
  let checked = false;
  let leaked = false;
  const proof = assertWithheldAfter(control, () => {checked = true; return leaked;}, 'denied wire received the write');
  await Promise.resolve();
  assert.equal(checked, false);
  leaked = true;
  release();
  await assert.rejects(proof, /denied wire received the write/);
  assert.equal(checked, true);
}
test('withholding is checked only after the allowed control receives the write', verifyWithholdingOrder);

/** A leak in either expired client fails only after the control receives the write. */
async function verifyExpiryWithholding() {
  for (const leaking of [0, 1]) {
    let release!: () => void;
    const control = new Promise<void>(done => {release = done;});
    let checked = false;
    const proof = assertExpiryWithheldAfter(control, [0, 1].map(index => () => {checked = true; return index === leaking;}));
    await Promise.resolve();
    assert.equal(checked, false);
    release();
    await assert.rejects(proof, /expired client received the write/);
    assert.equal(checked, true);
  }
}
test('expiry proof waits for the allowed write and checks each denied client', verifyExpiryWithholding);
