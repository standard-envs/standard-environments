import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import test from 'node:test';
import {hookTimeoutMs, isRunning, runBash, spawnScript, waitStdoutHook} from './release-helpers.ts';

/** The grandchild id printed on the first line. Empty output is not a pid. */
function descendantPid(stdout: string): number {
  const pid = Number(stdout.trim().split('\n')[0]);
  if (!Number.isSafeInteger(pid) || pid <= 0) throw new Error(`no descendant PID in stdout: ${JSON.stringify(stdout)}`);
  return pid;
}

test('descendantPid rejects a missing grandchild id', () => {
  /** Verify an empty capture cannot become process-group zero. */
  // Review (2026-12-06), shown invalid: Code rule 2 requires these callback
  // docstrings, which is why this follow-up adds them.
  assert.throws(/** Reject an empty capture. */ () => descendantPid(''), /no descendant PID/);
  assert.throws(/** Reject process-group zero. */ () => descendantPid('0\n'), /no descendant PID/);
  assert.equal(descendantPid('123\nrest'), 123);
});

test('waitStdoutHook rejects when the child exits before the marker', {timeout: hookTimeoutMs},
  /** Verify the hook follows child close and does not wait on a clock. */
  async () => {
    const proc = spawn('bash', ['-c', 'exit 3']);
    await assert.rejects(() => waitStdoutHook(proc, 'NEVER_EMITTED'), /process exited \(3\) before NEVER_EMITTED/);
  });

test('waitStdoutHook detaches stream and close listeners after settling', {timeout: hookTimeoutMs},
  /** Verify waitStdoutHook removes stdout, stderr, and close listeners on resolve and on child exit. */
  async () => {
    const resolved = spawn('bash', ['-c', 'echo READY']);
    await waitStdoutHook(resolved, 'READY');
    assert.equal(resolved.stdout?.listenerCount('data'), 0);
    assert.equal(resolved.stderr?.listenerCount('data'), 0);
    assert.equal(resolved.listenerCount('close'), 0);

    const closed = spawn('bash', ['-c', 'exit 4']);
    await assert.rejects(() => waitStdoutHook(closed, 'NEVER_EMITTED'), /process exited \(4\) before NEVER_EMITTED/);
    assert.equal(closed.stdout?.listenerCount('data'), 0);
    assert.equal(closed.stderr?.listenerCount('data'), 0);
    assert.equal(closed.listenerCount('close'), 0);
  });

test('spawnScript kills a script that outlives its deadline', {timeout: hookTimeoutMs},
  /** Verify a hung release script fails its test instead of blocking node and outliving it as an orphan. */
  () => {
    const started = performance.now();
    const res = spawnScript(['-c', 'sleep 3 & echo $!; wait'], process.env, {timeoutMs: 200});
    assert.ok(performance.now() - started < 1000, 'returns at the deadline, not when the child exits');
    assert.equal(res.signal, 'SIGKILL');
    const child = Number(res.stdout.trim());
    assert.ok(child > 0);
    assert.equal(isRunning(child), false, 'the script child dies with it');
  });

test('spawnScript keeps its deadline after bash exits while a child still holds the output pipe', {timeout: hookTimeoutMs},
  /** Verify a script that exits early cannot leave node waiting on a pipe its background child keeps open. */
  () => {
    const started = performance.now();
    const res = spawnScript(['-c', 'sleep 3 & echo $!'], process.env, {timeoutMs: 200});
    assert.ok(performance.now() - started < 1000, 'returns at the deadline, not when the child closes the pipe');
    assert.equal(res.signal, 'SIGKILL');
    assert.equal(isRunning(Number(res.stdout.trim())), false, 'the child holding the pipe is killed');
  });

test('runBash kills the process group when the deadline passes', {timeout: hookTimeoutMs},
  /** Verify the one-shot deadline kills bash and a grandchild still in sleep. */
  t => {
    const started = Date.now();
    const res = runBash(['-c', 'sleep 30 & echo $!; wait'], process.env, 200);
    const pid = descendantPid(String(res.stdout));
    t.after(/** Kill the grandchild if the deadline left it running. */ () => {
      try { process.kill(pid, 'SIGKILL'); } catch { /* already gone */ }
    });
    assert.equal(res.status, 124);
    assert.ok(Date.now() - started < 2000, String(Date.now() - started));
    assert.equal(isRunning(pid), false);
  });

test('runBash keeps the deadline when bash exits and a child holds the pipe', {timeout: hookTimeoutMs},
  /** Verify a background sleep cannot outlive the deadline by holding stdout. */
  t => {
    const res = runBash(['-c', 'sleep 2 & echo $!'], process.env, 200);
    const pid = descendantPid(String(res.stdout));
    t.after(/** Kill the grandchild if the deadline left it running. */ () => {
      try { process.kill(pid, 'SIGKILL'); } catch { /* already gone */ }
    });
    assert.equal(res.status, 124);
    assert.equal(isRunning(pid), false);
  });

test('runBash kills the process group when the capture buffer fills', {timeout: hookTimeoutMs},
  /** Verify a full stdout buffer still ends the detached grandchild. */
  t => {
    const res = runBash(['-c', 'sleep 30 & echo $!; python3 -c \'print("x"*1500000)\'; wait'], process.env, 3000);
    const pid = descendantPid(String(res.stdout));
    t.after(/** Kill the grandchild if the buffer path left it running. */ () => {
      try { process.kill(pid, 'SIGKILL'); } catch { /* already gone */ }
    });
    assert.equal(isRunning(pid), false);
  });
