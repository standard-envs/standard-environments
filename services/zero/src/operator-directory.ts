import {mkdtemp, readdir, rm} from 'node:fs/promises';
import {basename, dirname, join} from 'node:path';

const PREFIX = 'operators-';

/** Remove the operator folders directly under *folder*; a missing `stop()` leaves them behind. */
async function removeOperatorDirectories(folder: string): Promise<void> {
  const entries = await readdir(folder, {withFileTypes: true});
  await Promise.all(entries.filter(/** An operator folder. */ entry => entry.isDirectory() && entry.name.startsWith(PREFIX))
    .map(/** Delete it with its files. */ entry => rm(join(folder, entry.name), {recursive: true, force: true})));
}

/** Make this launch's operator folder, first removing those no running zero-cache owns: one container serves a
 * replica folder, and beside the blue and green slots only the old single container, now gone, wrote. */
export async function makeOperatorDirectory(dataDirectory: string): Promise<string> {
  await removeOperatorDirectories(dataDirectory);
  if (['blue', 'green'].includes(basename(dataDirectory))) await removeOperatorDirectories(dirname(dataDirectory));
  return mkdtemp(join(dataDirectory, PREFIX));
}
