import assert from 'node:assert/strict';
import {chmod, mkdir, mkdtemp, readdir, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {basename, join} from 'node:path';
import test, {type TestContext} from 'node:test';
import {makeOperatorDirectory} from '../src/operator-directory.ts';

/** A throwaway directory tree holding one non-empty folder per path in *folders*. */
async function tree(t: TestContext, ...folders: string[]): Promise<string> {
  const root = await mkdtemp(join(tmpdir(), 'ge-zero-operators-'));
  t.after(/** Remove the fixture tree. */ () => rm(root, {recursive: true, force: true}));
  for (const folder of folders) {
    await mkdir(join(root, folder), {recursive: true});
    await writeFile(join(root, folder, 'sync-worker'), 'x');
  }
  return root;
}

for (const [slot, other] of [['blue', 'green'], ['green', 'blue']]) {
  /** The slot's start clears what no zero-cache owns, and leaves the other slot's live folder. */
  test(`the ${slot} slot removes its own and the old single container leftovers, and nothing else`, /** One slot layout. */ async t => {
    const data = await tree(t, 'operators-single', 'litestream', `${other}/operators-live`, `${slot}/operators-crashed`);
    const made = await makeOperatorDirectory(join(data, slot));
    assert.deepEqual((await readdir(data)).sort(), ['blue', 'green', 'litestream']);
    assert.deepEqual(await readdir(join(data, other)), ['operators-live']);
    assert.deepEqual(await readdir(join(data, slot)), [basename(made)]);
  });
}

/** `ge-zero-release.sh` deletes the old single container's replica only once it has stopped that container. */
test('a slot leaves the parent alone until the old single container is retired', /** One first swap. */ async t => {
  const data = await tree(t, 'operators-single', 'green/operators-crashed');
  await writeFile(join(data, 'replica.db'), 'x');
  const serving = await makeOperatorDirectory(join(data, 'green'));
  assert.deepEqual((await readdir(data)).sort(), ['green', 'operators-single', 'replica.db']);
  assert.deepEqual(await readdir(join(data, 'green')), [basename(serving)]);
  await rm(join(data, 'replica.db'));
  await makeOperatorDirectory(join(data, 'green'));
  assert.deepEqual(await readdir(data), ['green']);
});

/** Local development keeps one folder per checkout side by side, so only a slot looks upward. */
test('a replica folder that is not a slot leaves its parent alone', /** One checkout layout. */ async t => {
  const root = await tree(t, 'operators-neighbour', 'checkout/operators-crashed');
  const made = await makeOperatorDirectory(join(root, 'checkout'));
  assert.deepEqual((await readdir(root)).sort(), ['checkout', 'operators-neighbour']);
  assert.deepEqual(await readdir(join(root, 'checkout')), [basename(made)]);
});

/** Housekeeping never stops a start: a launcher that failed here would restart-loop. */
test('a leftover that cannot be deleted is named in one warning and the launch goes on', /** One stuck folder. */ async t => {
  const data = await tree(t, 'operators-stuck/locked', 'operators-gone', 'green/operators-crashed');
  const warn = t.mock.method(console, 'warn', /** Keep the test output clean. */ () => {});
  await chmod(join(data, 'operators-stuck', 'locked'), 0o500);
  try {
    const made = await makeOperatorDirectory(join(data, 'green'));
    assert.deepEqual((await readdir(data)).sort(), ['green', 'operators-stuck']);
    assert.deepEqual(await readdir(join(data, 'green')), [basename(made)]);
    assert.equal(warn.mock.callCount(), 1);
    assert.match(String(warn.mock.calls[0].arguments[0]), /operators-stuck.*(EACCES|EPERM)/);
  } finally {
    await chmod(join(data, 'operators-stuck', 'locked'), 0o700);
  }
});

/** The same for a folder that cannot be listed at all. */
test('a parent that cannot be listed is named in one warning and the launch goes on', /** An unreadable parent. */ async t => {
  const data = await tree(t, 'green/operators-crashed');
  const warn = t.mock.method(console, 'warn', /** Keep the test output clean. */ () => {});
  await chmod(data, 0o300);
  try {
    const made = await makeOperatorDirectory(join(data, 'green'));
    assert.deepEqual(await readdir(join(data, 'green')), [basename(made)]);
    assert.equal(warn.mock.callCount(), 1);
    assert.ok(String(warn.mock.calls[0].arguments[0]).includes(`${data}:`));
  } finally {
    await chmod(data, 0o700);
  }
});
