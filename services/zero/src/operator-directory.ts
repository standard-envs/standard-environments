import {existsSync} from 'node:fs';
import {mkdtemp, readdir, rm} from 'node:fs/promises';
import {basename, dirname, join} from 'node:path';

const PREFIX = 'operators-';

/** Warn and go on: cleanup is housekeeping, and a launch that failed here would restart-loop. */
function leftBehind(path: string, error: Error): [] {
  console.warn(`leftover operator folders not cleared at ${path}: ${error.message}`);
  return [];
}

/** Remove the operator folders directly under *folder*; a missing `stop()` leaves them behind. */
async function removeOperatorDirectories(folder: string): Promise<void> {
  const entries = await readdir(folder, {withFileTypes: true})
    .catch(/** Nothing to clear in a folder that cannot be listed. */ error => leftBehind(folder, error));
  await Promise.all(entries.filter(/** An operator folder. */ entry => entry.isDirectory() && entry.name.startsWith(PREFIX))
    .map(/** Delete it with its files. */ entry => {
      const leftover = join(folder, entry.name);
      return rm(leftover, {recursive: true, force: true})
        .catch(/** Leave this one and clear the rest. */ error => leftBehind(leftover, error));
    }));
}

/** Make this launch's operator folder, first removing those no running zero-cache owns: one container serves a
 * replica folder, and beside the blue and green slots only the old single container ever wrote. */
export async function makeOperatorDirectory(dataDirectory: string): Promise<string> {
  // Review note (2026-12-04): no lock guards a running launch's folder from a second start on one replica
  // folder, which was already unsupported: both would share `replica.db`.
  await removeOperatorDirectories(dataDirectory);
  const parent = dirname(dataDirectory);
  // The old single container may still serve until `ge-zero-release.sh` has stopped it and deleted its replica.
  const retired = ['blue', 'green'].includes(basename(dataDirectory)) && !existsSync(join(parent, 'replica.db'));
  if (retired) await removeOperatorDirectories(parent);
  return mkdtemp(join(dataDirectory, PREFIX));
}
