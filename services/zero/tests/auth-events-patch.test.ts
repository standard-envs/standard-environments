import assert from 'node:assert/strict';
import {copyFile, mkdir, mkdtemp, readFile, rm, symlink, writeFile} from 'node:fs/promises';
import {homedir} from 'node:os';
import {dirname, join, resolve} from 'node:path';
import test from 'node:test';
import {applyAuthEventsProofPatch} from '../proof/auth-events-patch.ts';

// A Zero version change requires updating and reverifying this pinned proof.
const sourceRoot = resolve(import.meta.dirname, '../node_modules/@rocicorp/zero');
const files = ['zero-protocol/src/query-server.js', 'zero-cache/src/custom-queries/transform-query.js',
  ...['connection-context-manager', 'snapshotter', 'client-handler', 'view-syncer'].map(/** Build each view-syncer source path. */ name => `zero-cache/src/services/view-syncer/${name}.js`)];

/** Copy patched package files into a disposable fixture. */
async function fixture(isolated = true): Promise<{root: string; packageRoot: string; remove: () => Promise<void>}> {
  const directory = join(homedir(), '.cache/ge-zero-events-proof', isolated ? '.worktrees' : 'outside-worktrees');
  await mkdir(directory, {recursive: true});
  const root = await mkdtemp(join(directory, 'patch-'));
  const packageRoot = join(root, 'node_modules/@rocicorp/zero');
  await mkdir(packageRoot, {recursive: true});
  await copyFile(join(sourceRoot, 'package.json'), join(packageRoot, 'package.json'));
  for (const file of files) {
    await mkdir(dirname(join(packageRoot, 'out', file)), {recursive: true});
    await copyFile(join(sourceRoot, 'out', file), join(packageRoot, 'out', file));
  }
  return {root, packageRoot, remove: /** Remove the disposable patch fixture. */ () => rm(root, {recursive: true, force: true})};
}

/** Verify patch idempotence against the pinned package. */
async function verifyPatchIdempotence() {
  const value = await fixture();
  try {
    await applyAuthEventsProofPatch(value.root);
    const before = await Promise.all(files.map(/** Read each patched source. */ file => readFile(join(value.packageRoot, 'out', file), 'utf8')));
    assert.match(before[0], /authorizationExpiresAt: valita_exports\.number\(\)\.optional\(\)/);
    assert.match(before[1], /invalidateAuthorization\(\)\s*\{\s*this\.#cache\.destroy\(\)/);
    assert.match(before[2], /revalidateAt: this\.#nextRevalidateAt\(authorizationExpiresAt\)/);
    assert.match(before[3], /previous\.revision !== current\.revision.*ge-authorization-change/);
    assert.match(before[4], /if \(!this\.#authorizationAllowed\(\)\) return/);
    assert.match(before[5], /case "ge-authorization-change": this\.#geAuthorizationPending = true/);
    await applyAuthEventsProofPatch(value.root);
    assert.deepEqual(await Promise.all(files.map(/** Read each patched source again. */ file => readFile(join(value.packageRoot, 'out', file), 'utf8'))), before);
    assert.ok(before.every(/** Check the proof marker on each source. */ source => source.startsWith('//# ge-auth-events-proof:1\n')));
  } finally {await value.remove();}
}
test('proof patch applies reproducibly and a second application changes no bytes', verifyPatchIdempotence);

/** Verify source validation precedes every write. */
async function verifySourceMismatch() {
  const value = await fixture();
  try {
    const first = join(value.packageRoot, 'out', files[0]);
    const original = await readFile(first, 'utf8');
    await writeFile(join(value.packageRoot, 'out', files.at(-1)!), 'unexpected upstream source');
    await assert.rejects(applyAuthEventsProofPatch(value.root), /Unexpected pinned source/);
    assert.equal(await readFile(first, 'utf8'), original);
  } finally {await value.remove();}
}
test('source mismatch in the final file refuses every package write', verifySourceMismatch);

/** Verify the package version is pinned. */
async function verifyPackageVersion() {
  const value = await fixture();
  try {
    await writeFile(join(value.packageRoot, 'package.json'), JSON.stringify({version: '1.11.5'}));
    await assert.rejects(applyAuthEventsProofPatch(value.root), /requires Zero 1\.12\.0/);
  } finally {await value.remove();}
}
test('a matching source with a different package version is refused', verifyPackageVersion);

/** Keep patch writes inside the isolated installation. */
async function verifyDependencySymlink() {
  const value = await fixture();
  try {
    await rm(value.packageRoot, {recursive: true});
    await symlink(sourceRoot, value.packageRoot, 'dir');
    await assert.rejects(applyAuthEventsProofPatch(value.root), /refuses shared dependencies/);
  } finally {await value.remove();}
}
test('a dependency symlink cannot patch a shared installation', verifyDependencySymlink);

/** Reject source files linked outside the installation. */
async function verifySourceSymlink() {
  const value = await fixture();
  try {
    const path = join(value.packageRoot, 'out', files[0]);
    await rm(path);
    await symlink(join(sourceRoot, 'out', files[0]), path);
    await assert.rejects(applyAuthEventsProofPatch(value.root), /refuses shared source files/);
  } finally {await value.remove();}
}
test('a source-file symlink cannot patch another installation', verifySourceSymlink);

/** Verify the worktree boundary before patching. */
async function verifyWorktreeBoundary() {
  const value = await fixture(false);
  try {
    const paths = [join(value.packageRoot, 'package.json'), ...files.map(/** Build each owned source path. */ file => join(value.packageRoot, 'out', file))];
    const before = await Promise.all(paths.map(/** Read each source before rejection. */ path => readFile(path)));
    await assert.rejects(applyAuthEventsProofPatch(value.root), /requires an isolated worktree/);
    assert.deepEqual(await Promise.all(paths.map(/** Read each source after rejection. */ path => readFile(path))), before);
  } finally {await value.remove();}
}
test('a service root outside an isolated worktree is rejected before any write', verifyWorktreeBoundary);
