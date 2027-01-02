const BLOCK = 512;

/** One relative archive path and its immutable file bytes. */
export interface TarGzEntry {
  readonly path: string;
  readonly file: Blob;
}

/** Write *text* into *header* at *offset*, at most *length* bytes. */
function put(header: Uint8Array, offset: number, length: number, text: string) {
  header.set(new TextEncoder().encode(text).subarray(0, length), offset);
}

/** Split a ustar member path into prefix (<=155 B) and name (<=100 B), or throw if too long. */
export function validateTarPath(path: string): { readonly prefix: string; readonly name: string } {
  const bytes = new TextEncoder().encode(path);
  let prefix = "";
  let name = path;
  if (bytes.length > 100) {
    const cut = path.lastIndexOf("/", path.length - 1);
    if (cut <= 0) throw new Error(`${path} is too long to upload.`);
    prefix = path.slice(0, cut);
    name = path.slice(cut + 1);
    if (
      new TextEncoder().encode(name).length > 100 ||
      new TextEncoder().encode(prefix).length > 155
    ) {
      throw new Error(`${path} is too long to upload.`);
    }
  }
  return { prefix, name };
}

/** Build a ustar header for a regular file, splitting long paths into prefix and name. */
function tarHeader(path: string, size: number, executable: boolean): Uint8Array<ArrayBuffer> {
  const { prefix, name } = validateTarPath(path);
  const header = new Uint8Array(BLOCK);
  put(header, 0, 100, name);
  put(header, 100, 8, executable ? "0000755\0" : "0000644\0");
  put(header, 108, 8, "0000000\0");
  put(header, 116, 8, "0000000\0");
  put(header, 124, 12, `${size.toString(8).padStart(11, "0")}\0`);
  put(header, 136, 12, "00000000000\0");
  put(header, 148, 8, "        ");
  put(header, 156, 1, "0");
  put(header, 257, 6, "ustar\0");
  put(header, 263, 2, "00");
  put(header, 345, 155, prefix);
  const sum = header.reduce((total, byte) => total + byte, 0);
  put(header, 148, 8, `${sum.toString(8).padStart(6, "0")}\0 `);
  return header;
}

/** Exact decoded ustar byte length, including headers, 512-byte padding and end blocks. */
export function tarUncompressedBytes(sizes: readonly number[]): number {
  let total = BLOCK * 2;
  for (const size of sizes) {
    total += BLOCK + Math.ceil(size / BLOCK) * BLOCK;
  }
  return total;
}

/** Pack regular files into a gzipped ustar archive in the given order. */
export async function packTarGz(
  files: readonly TarGzEntry[],
  options: { readonly executableShebangs?: boolean } = {},
): Promise<Blob> {
  if (typeof CompressionStream !== "function") {
    throw new Error("This browser does not support gzip archive packing.");
  }
  const detectShebang = options.executableShebangs === true;
  const parts: BlobPart[] = [];
  for (const { path, file } of files) {
    let executable = false;
    if (detectShebang) {
      const head = new Uint8Array(await file.slice(0, 2).arrayBuffer());
      executable = head.length === 2 && head[0] === 0x23 && head[1] === 0x21;
    }
    parts.push(tarHeader(path, file.size, executable), file);
    const padding = (BLOCK - (file.size % BLOCK)) % BLOCK;
    if (padding) parts.push(new Uint8Array(padding));
  }
  parts.push(new Uint8Array(BLOCK * 2));
  const tarBlob = new Blob(parts);
  const source: ReadableStream<Uint8Array<ArrayBuffer>> =
    typeof tarBlob.stream === "function"
      ? (tarBlob.stream() as ReadableStream<Uint8Array<ArrayBuffer>>)
      : new ReadableStream<Uint8Array<ArrayBuffer>>({
          async start(controller) {
            controller.enqueue(new Uint8Array(await tarBlob.arrayBuffer()));
            controller.close();
          },
        });
  const gzip = source.pipeThrough(new CompressionStream("gzip"));
  return new Response(gzip).blob();
}
