const CRC_TABLE = Array.from({ length: 256 }, (_, n) => {
  let c = n;
  for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
  return c >>> 0;
});

/** CRC-32 (IEEE) of `bytes`, as the zip format records it. */
export function crc32(bytes: Uint8Array): number {
  let c = 0xffffffff;
  for (const byte of bytes) c = CRC_TABLE[(c ^ byte) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

/** Build a store-only (uncompressed) zip archive of UTF-8 text files; no dependency, and any unzip tool opens it. */
export function zipStore(files: readonly { name: string; content: string }[], when: Date = new Date()): Uint8Array {
  const encoder = new TextEncoder();
  const dosTime = (when.getUTCHours() << 11) | (when.getUTCMinutes() << 5) | (when.getUTCSeconds() >> 1);
  const dosDate = (Math.max(when.getUTCFullYear() - 1980, 0) << 9) | ((when.getUTCMonth() + 1) << 5) | when.getUTCDate();
  const chunks: Uint8Array[] = [];
  const central: Uint8Array[] = [];
  let offset = 0;
  /** A little-endian record of 16- and 32-bit fields, in the order given. */
  const record = (fields: readonly (readonly [number, 2 | 4])[]) => {
    const out = new DataView(new ArrayBuffer(fields.reduce((n, [, size]) => n + size, 0)));
    let at = 0;
    for (const [value, size] of fields) { if (size === 2) out.setUint16(at, value, true); else out.setUint32(at, value, true); at += size; }
    return new Uint8Array(out.buffer);
  };
  for (const file of files) {
    const name = encoder.encode(file.name), data = encoder.encode(file.content), crc = crc32(data);
    const shared = [[0x0800, 2], [0, 2], [dosTime, 2], [dosDate, 2], [crc, 4], [data.length, 4], [data.length, 4], [name.length, 2], [0, 2]] as const;
    const local = [record([[0x04034b50, 4], [20, 2], ...shared]), name, data];
    central.push(record([[0x02014b50, 4], [20, 2], [20, 2], ...shared.slice(0, 8), [0, 2], [0, 2], [0, 2], [0, 2], [0, 4], [offset, 4]]), name);
    chunks.push(...local);
    offset += local.reduce((n, part) => n + part.length, 0);
  }
  const size = central.reduce((n, part) => n + part.length, 0);
  const end = record([[0x06054b50, 4], [0, 2], [0, 2], [files.length, 2], [files.length, 2], [size, 4], [offset, 4], [0, 2]]);
  const all = [...chunks, ...central, end];
  const out = new Uint8Array(all.reduce((n, part) => n + part.length, 0));
  let at = 0;
  for (const part of all) { out.set(part, at); at += part.length; }
  return out;
}
