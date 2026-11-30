import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {resolve} from 'node:path';
import test from 'node:test';

// A Zero version change requires re-reading these seams: an open tab's fresh token re-runs its queries through them.
const source = resolve(import.meta.dirname, '../node_modules/@rocicorp/zero/out/zero-cache/src');
const selector = {clientID: 'client', wsID: 'socket'};

/** The pinned zero-cache's own connection manager holding one connection under `token-1`. */
async function connected() {
  const {ConnectionContextManagerImpl} = await import(`${source}/services/view-syncer/connection-context-manager.js`);
  const manager = new ConnectionContextManagerImpl({}, 5, 5, undefined, undefined, undefined);
  const first = manager.registerConnection(selector, {...selector, userID: 'alice', requestHeaders: {}}, {type: 'opaque', raw: 'token-1'});
  return {manager, first};
}

test('a token that differs raises the connection revision in the pinned zero-cache', /** A fresh mint is a changed token. */ async () => {
  const {manager, first} = await connected();
  const changed = await manager.updateAuth(selector, {auth: 'token-2'});
  assert.equal(changed.revision, first.revision + 1);
  assert.equal(changed.state, 'provisional');
});

test('the same token again leaves the revision where it was', /** No re-run without a changed token. */ async () => {
  const {manager, first} = await connected();
  assert.equal((await manager.updateAuth(selector, {auth: 'token-1'})).revision, first.revision);
});

test('a raised revision makes the pinned zero-cache re-validate and re-transform every query of the client', /** Pin both hand-offs. */ () => {
  const handler = readFileSync(`${source}/workers/syncer-ws-message-handler.js`, 'utf8');
  assert.match(handler, /authRevisionChanged = \(await this\.#connContextManager\.updateAuth\(this\.#connectionSelector, msg\[1\]\)\)\.revision !== initialConnCtx\.revision;\s*await viewSyncer\.updateAuth\(this\.#connectionSelector, msg, authRevisionChanged\)/);
  const syncer = readFileSync(`${source}/services/view-syncer/view-syncer.js`, 'utf8');
  assert.match(syncer, /async updateAuth\(selector, msg, authRevisionChanged\) \{[^}]*if \(!authRevisionChanged\) \{[^}]*return;\s*\}[^}]*#validateCurrentConnection\(selector\);[^}]*#handleConfigUpdate\(lc, clientID, \{\}, cvr, "all", void 0, validatedConnCtx\)/);
});
