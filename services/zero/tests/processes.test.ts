import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import test from 'node:test';
import {stopChildren} from '../src/processes.ts';

test('shutdown waits while a real child closes its storage', async () => {
  const child = spawn(process.execPath, ['-e', `
    process.on('SIGTERM', () => {
      process.send('closing-storage');
      setTimeout(() => process.exit(7), 100);
    });
    process.send('ready');
    setInterval(() => {}, 1000);
  `], {stdio: ['ignore', 'ignore', 'ignore', 'ipc']});
  await once(child, 'message');
  const closing = once(child, 'message');
  const shutdown = stopChildren([child], 3000);
  await closing;
  assert.equal(child.exitCode, null);
  await shutdown;
  assert.equal(child.exitCode, 7);
});
