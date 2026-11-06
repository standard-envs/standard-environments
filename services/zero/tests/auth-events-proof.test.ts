import assert from 'node:assert/strict';
import test from 'node:test';
import {assertBeforeDeadline, assertExpiryCloseTiming, assertExpiryWithheldAfter, assertOpenBeforeDeadline, assertWindow, assertWithheldAfter, assertWithheldAfterBoth, decodeDownstream, windowCount} from '../proof/auth-events-checks.ts';

/** Check the comparison prerequisites for both modes. */
function verifyComparisonWindows() {
  assert.throws(/** Reject a baseline with no windows. */ () => windowCount(false, undefined, '0'), /requires.*window/);
  assert.throws(/** Reject an unfocused candidate with no windows. */ () => windowCount(true, undefined, '0'), /requires.*window/);
  assert.equal(windowCount(true, 'groups', '0'), 0);
  assert.equal(windowCount(false, undefined, undefined), 3);
  assert.throws(/** Reject a baseline without client a. */ () => assertWindow([], false), /client a/);
  assert.throws(/** Reject a baseline without client b. */ () => assertWindow([{user: 'a', status: 200}], false), /client b/);
  assert.throws(/** Reject failed authorization for client a. */ () => assertWindow([{user: 'a', status: 503}, {user: 'b', status: 200}], false), /client a/);
  assert.doesNotThrow(/** Accept successful authorization for both clients. */ () => assertWindow([{user: 'a', status: 200}, {user: 'b', status: 200}], false));
  assert.throws(/** Reject authorization reads in a candidate window. */ () => assertWindow([{user: 'a', status: 200}], true), /no authorization reads/);
}
test('normal comparisons require windows and successful baseline reads from both clients', verifyComparisonWindows);

/** Reject invalid downstream message shapes. */
function verifyDownstreamSchema() {
  assert.deepEqual(decodeDownstream('["pokeStart",{"pokeID":"p","baseCookie":null}]'),
    ['pokeStart', {pokeID: 'p', baseCookie: null}]);
  assert.throws(/** Reject a poke-start frame with the wrong field. */ () => decodeDownstream('["pokeStart",{"pokeID":"p","cookie":"wrong"}]'));
  assert.throws(/** Reject a poke-end frame with the wrong field. */ () => decodeDownstream('["pokeEnd",{"pokeID":"p","baseCookie":null}]'));
}
test('raw socket messages use the pinned tagged protocol schema', verifyDownstreamSchema);

/** Hold the control and expose a leak before releasing it. */
async function verifyWithholdingOrder() {
  let release!: () => void;
  const control = new Promise<void>(/** Capture the control release function. */ done => {release = done;});
  let checked = false;
  let leaked = false;
  const proof = assertWithheldAfter(control, /** Record the denial check and return the simulated leak. */ () => {checked = true; return leaked;}, 'denied wire received the write');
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
    const control = new Promise<void>(/** Capture the control release function. */ done => {release = done;});
    let checked = false;
    const proof = assertExpiryWithheldAfter(control, [0, 1].map(/** Build a leak check for each expired client. */ index => /** Record the check and identify the leaking client. */ () => {checked = true; return index === leaking;}));
    await Promise.resolve();
    assert.equal(checked, false);
    release();
    await assert.rejects(proof, /expired client received the write/);
    assert.equal(checked, true);
  }
}
test('expiry proof waits for the allowed write and checks each denied client', verifyExpiryWithholding);

/** Delay the denied socket close and expose a leak before it completes. */
async function verifyBothSendPaths() {
  let release!: () => void;
  const closed = new Promise<void>(/** Capture the denied socket close. */ done => {release = done;});
  let checked = false;
  let leaked = false;
  const proof = assertWithheldAfterBoth(Promise.resolve(), closed,
    /** Record the wire check and return the simulated leak. */ () => {checked = true; return leaked;}, 'denied wire received data');
  await Promise.resolve();
  assert.equal(checked, false);
  leaked = true;
  release();
  await assert.rejects(proof, /denied wire received data/);
}
test('wire checks wait for the allowed send and denied socket close', verifyBothSendPaths);

/** Reject disablement evidence from an expired or already closed socket. */
function verifyDisablementWitness() {
  assert.doesNotThrow(/** Accept an open socket before its deadline. */ () => assertOpenBeforeDeadline(false, 100, 99));
  assert.throws(/** Reject a socket that was already closed. */ () => assertOpenBeforeDeadline(true, 100, 99), /already closed/);
  assert.throws(/** Reject a socket at its deadline. */ () => assertOpenBeforeDeadline(false, 100, 100), /expiry deadline/);
  assert.throws(/** Reject a close observed after the deadline. */ () => assertBeforeDeadline(100, 101), /expiry deadline/);
}
test('disablement requires an open witness and a close before expiry', verifyDisablementWitness);

/** An immediate error frame cannot hide a socket close after the deadline. */
function verifyActualCloseTiming() {
  const expiry = 1000;
  const promptError = 1000;
  assert.equal(promptError - expiry, 0);
  assert.throws(/** Reject a close one second after expiry. */ () => assertExpiryCloseTiming(expiry, 2000), /close arrived 1000ms late/);
  assert.equal(assertExpiryCloseTiming(expiry, 1999), 999);
  assert.throws(/** Reject a close before expiry. */ () => assertExpiryCloseTiming(expiry, 999), /close arrived -1ms late/);
}
test('expiry timing measures the actual close rather than the error frame', verifyActualCloseTiming);
