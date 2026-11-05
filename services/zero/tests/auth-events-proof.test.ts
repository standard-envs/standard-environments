import assert from 'node:assert/strict';
import test from 'node:test';
import {assertWindow, decodeDownstream, windowCount} from '../proof/auth-events-checks.ts';

test('normal comparisons require windows and successful baseline reads from both clients', () => {
  assert.throws(() => windowCount(false, undefined, '0'), /requires.*window/);
  assert.throws(() => windowCount(true, undefined, '0'), /requires.*window/);
  assert.equal(windowCount(true, 'groups', '0'), 0);
  assert.equal(windowCount(false, undefined, undefined), 3);
  assert.throws(() => assertWindow([], false), /client a/);
  assert.throws(() => assertWindow([{user: 'a', status: 200}], false), /client b/);
  assert.throws(() => assertWindow([{user: 'a', status: 503}, {user: 'b', status: 200}], false), /client a/);
  assert.doesNotThrow(() => assertWindow([{user: 'a', status: 200}, {user: 'b', status: 200}], false));
  assert.throws(() => assertWindow([{user: 'a', status: 200}], true), /no authorization reads/);
});

test('raw socket messages use the pinned tagged protocol schema', () => {
  assert.deepEqual(decodeDownstream('["pokeStart",{"pokeID":"p","baseCookie":null}]'),
    ['pokeStart', {pokeID: 'p', baseCookie: null}]);
  assert.throws(() => decodeDownstream('["pokeStart",{"pokeID":"p","cookie":"wrong"}]'));
  assert.throws(() => decodeDownstream('["pokeEnd",{"pokeID":"p","baseCookie":null}]'));
});
