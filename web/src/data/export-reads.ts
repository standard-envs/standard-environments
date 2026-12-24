/** Reads every export of this page may have open together: on 2026-12-24 one export's 17 lists and 60 trace reads
 *  at once took every API connection. */
const EXPORT_READS = 4;
let open = 0;
const waiting: (() => void)[] = [];

/** Run one read of an export once one of the shared places is free; the place goes to the read waiting longest. */
export async function exportRead<T>(read: () => Promise<T>): Promise<T> {
  if (open < EXPORT_READS) open++;
  else await new Promise<void>((start) => waiting.push(start));
  try { return await read(); } finally {
    const next = waiting.shift();
    if (next) next();
    else open--;
  }
}
