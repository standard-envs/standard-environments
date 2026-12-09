import {mkdir, mkdtemp} from 'node:fs/promises';
import {homedir} from 'node:os';
import {join} from 'node:path';

/** Keep test socket paths short even when the gate's TMPDIR contains a long worktree name. */
export async function socketDirectory(): Promise<string> {
  const root = join(homedir(), '.cache', 'ge-zero-sockets');
  await mkdir(root, {recursive: true, mode: 0o700});
  return mkdtemp(join(root, 's-'));
}
