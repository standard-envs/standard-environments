import assert from 'node:assert/strict';
import {mkdir, mkdtemp, readdir, rm, writeFile} from 'node:fs/promises';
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

test('a slot removes its own and the old single container leftovers, and nothing else', async t => {
  const data = await tree(t, 'operators-single', 'litestream', 'blue/operators-live', 'green/operators-crashed');
  const made = await makeOperatorDirectory(join(data, 'green'));
  assert.deepEqual((await readdir(data)).sort(), ['blue', 'green', 'litestream']);
  assert.deepEqual(await readdir(join(data, 'blue')), ['operators-live']);
  assert.deepEqual(await readdir(join(data, 'green')), [basename(made)]);
});

test('a replica folder that is not a slot leaves its parent alone', async t => {
  const root = await tree(t, 'operators-neighbour', 'checkout/operators-crashed');
  const made = await makeOperatorDirectory(join(root, 'checkout'));
  assert.deepEqual((await readdir(root)).sort(), ['checkout', 'operators-neighbour']);
  assert.deepEqual(await readdir(join(root, 'checkout')), [basename(made)]);
});
