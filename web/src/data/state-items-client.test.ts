// @vitest-environment node
import { afterEach, describe, expect, it, vi } from "vitest";

import { DatasetRequestError } from "./dataset-client";
import {
  buildStateItemsArchive,
  MAX_STATE_ITEM_JSON_BYTES,
  MAX_STATE_ITEM_TEXT_BYTES,
  MAX_STATE_ITEMS_COMPRESSED_BYTES,
  MAX_STATE_ITEMS_HEADERS,
  saveStateItems,
  type StagedStateItemFile,
  validateAndStageStateItemFile,
  validateStateItemId,
} from "./state-items-client";

const REV_ONE = "a".repeat(64);
const REQ_ONE = "11111111-1111-4111-8111-111111111111";

/** Decode a gzipped ustar Blob into `{ path, mode, text }` entries. */
async function unpackTarGz(archive: Blob): Promise<{ path: string; mode: string; text: string }[]> {
  const raw = new Uint8Array(
    await new Response(archive.stream().pipeThrough(new DecompressionStream("gzip"))).arrayBuffer(),
  );
  const read = (start: number, length: number) =>
    new TextDecoder().decode(raw.subarray(start, start + length)).replace(/\0[\s\S]*$/, "");
  const entries: { path: string; mode: string; text: string }[] = [];
  for (let offset = 0; offset < raw.length && raw[offset] !== 0;) {
    const prefix = read(offset + 345, 155);
    const name = read(offset, 100);
    const mode = read(offset + 100, 8).trim();
    const size = Number.parseInt(read(offset + 124, 12).trim(), 8);
    const path = prefix ? `${prefix}/${name}` : name;
    const bodyStart = offset + 512;
    entries.push({ path, mode, text: new TextDecoder().decode(raw.subarray(bodyStart, bodyStart + size)) });
    offset = bodyStart + Math.ceil(size / 512) * 512;
  }
  return entries;
}

/** Build a File-like object from a filename and text or raw bytes. */
function makeFile(name: string, content: string | Uint8Array<ArrayBuffer>): Pick<File, "name" | "size" | "arrayBuffer"> {
  const bytes = typeof content === "string" ? new TextEncoder().encode(content) : content;
  const copy = new Uint8Array(bytes.byteLength);
  copy.set(bytes);
  return {
    name,
    size: copy.byteLength,
    arrayBuffer: async () => copy.buffer,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("state-items client validation and packaging", () => {
  it("validates item IDs against the portable 96-character grammar", () => {
    expect(validateStateItemId("fixture-1.v2_a")).toBeNull();
    expect(validateStateItemId("")).toMatch(/Enter an item ID/i);
    expect(validateStateItemId("UpperCase")).toMatch(/lowercase/i);
    expect(validateStateItemId("-bad")).toMatch(/start with a lowercase/i);
    expect(validateStateItemId("a".repeat(97))).toMatch(/96 characters/i);
  });

  it("packages mixed UTF-8 fixtures and optional notes with mode 0644 and exact digests", async () => {
    const csv = await validateAndStageStateItemFile(makeFile("orders.csv", "id,total\n1,42\n"));
    const json = await validateAndStageStateItemFile(makeFile("config.json", '{"mode":"demo"}\n'));
    const sql = await validateAndStageStateItemFile(makeFile("seed.sql", "SELECT 1;\n"));
    const txt = await validateAndStageStateItemFile(makeFile("readme.txt", "Fixture context\n"));

    const built = await buildStateItemsArchive({
      itemId: "mixed-fixture.1",
      files: [txt, sql, json, csv],
      notes: "Reviewed fixture set\n",
      reviewedRedacted: true,
    });

    const entries = await unpackTarGz(built.archive);
    expect(entries.map((entry) => entry.path)).toEqual([
      "artifact.json",
      "items/config.json",
      "items/notes.txt",
      "items/orders.csv",
      "items/readme.txt",
      "items/seed.sql",
    ]);
    expect(entries.every((entry) => entry.mode === "0000644")).toBe(true);
    const parsed = JSON.parse(entries[0]!.text) as Record<string, unknown>;
    expect(parsed).toEqual(built.manifest);
    expect(built.manifest.privacy).toEqual({ redacted: true });
    expect(built.manifest.section).toBe("state-items");
    expect(built.manifest.files["items/orders.csv"]).toEqual({ bytes: csv.bytes, sha256: csv.sha256 });
    expect(entries.find((entry) => entry.path === "items/notes.txt")?.text).toBe("Reviewed fixture set\n");
  });

  it("stages and packs 95-100 byte leaf filenames via ustar prefix splitting and rejects >100 byte leaves", async () => {
    const longLeaf = `${"a".repeat(92)}.csv`; // 96-byte leaf -> 102-byte items/<leaf> path
    const staged = await validateAndStageStateItemFile(makeFile(longLeaf, "k,v\n1,2\n"));
    const built = await buildStateItemsArchive({
      itemId: "long-leaf-1",
      files: [staged],
      reviewedRedacted: true,
    });
    const entries = await unpackTarGz(built.archive);
    expect(entries.map((entry) => entry.path)).toEqual(["artifact.json", `items/${longLeaf}`]);
    expect(entries.every((entry) => entry.mode === "0000644")).toBe(true);

    const tooLongLeaf = `${"a".repeat(97)}.csv`; // 101-byte leaf exceeds ustar name field
    await expect(validateAndStageStateItemFile(makeFile(tooLongLeaf, "k,v\n"))).rejects.toThrow(/too long to upload/i);
  });

  it("refuses .env files, traversal names, disallowed extensions, binary bytes, shebangs, and bad JSON", async () => {
    await expect(validateAndStageStateItemFile(makeFile(".env", "KEY=1\n"))).rejects.toThrow(/environment file/i);
    await expect(validateAndStageStateItemFile(makeFile(".env.local", "KEY=1\n"))).rejects.toThrow(/environment file/i);
    await expect(validateAndStageStateItemFile(makeFile("../escape.csv", "a,b\n"))).rejects.toThrow(/Unsafe filename/i);
    await expect(validateAndStageStateItemFile(makeFile("sub/a.csv", "a,b\n"))).rejects.toThrow(/Unsafe filename/i);
    await expect(validateAndStageStateItemFile(makeFile("run.sh", "echo hi\n"))).rejects.toThrow(/unsupported file type/i);
    await expect(validateAndStageStateItemFile(makeFile("bad.csv", new Uint8Array([0x61, 0x00, 0x62])))).rejects.toThrow(
      /binary or control bytes/i,
    );
    await expect(validateAndStageStateItemFile(makeFile("bad-utf8.txt", new Uint8Array([0xff, 0xfe])))).rejects.toThrow(
      /not valid UTF-8/i,
    );
    await expect(validateAndStageStateItemFile(makeFile("script.txt", "#!/bin/sh\necho hi\n"))).rejects.toThrow(
      /starts with #!/i,
    );
    await expect(validateAndStageStateItemFile(makeFile("broken.json", "{not-json"))).rejects.toThrow(/not valid JSON/i);
  });

  it("enforces per-file 1 MiB JSON and 2 MiB text caps before packing", async () => {
    const overJson = {
      name: "big.json",
      size: MAX_STATE_ITEM_JSON_BYTES + 1,
      arrayBuffer: async () => new ArrayBuffer(0),
    };
    const overCsv = {
      name: "big.csv",
      size: MAX_STATE_ITEM_TEXT_BYTES + 1,
      arrayBuffer: async () => new ArrayBuffer(0),
    };
    await expect(validateAndStageStateItemFile(overJson)).rejects.toThrow(/1\.0 MB|1 MB|limit for \.json/i);
    await expect(validateAndStageStateItemFile(overCsv)).rejects.toThrow(/2\.0 MB|2 MB|limit for \.csv/i);
  });

  it("refuses case-insensitive duplicate filenames, notes.txt collisions, and unreviewed saves", async () => {
    const upper = await validateAndStageStateItemFile(makeFile("Notes.txt", "a\n"));
    const lower = await validateAndStageStateItemFile(makeFile("notes.txt", "b\n"));
    await expect(
      buildStateItemsArchive({
        itemId: "dup-1",
        files: [upper, lower],
        reviewedRedacted: true,
      }),
    ).rejects.toThrow(/Duplicate filename/i);

    await expect(
      buildStateItemsArchive({
        itemId: "notes-collision",
        files: [upper],
        notes: "extra notes",
        reviewedRedacted: true,
      }),
    ).rejects.toThrow(/notes\.txt collision/i);

    await expect(
      buildStateItemsArchive({
        itemId: "unreviewed-1",
        files: [lower],
        reviewedRedacted: false,
      }),
    ).rejects.toThrow(/reviewed locally for secrets/i);
  });

  it("refuses archives exceeding the 1,024 header cap before packing", async () => {
    const many: StagedStateItemFile[] = Array.from({ length: MAX_STATE_ITEMS_HEADERS }, (_, index) => ({
      name: `f${index}.txt`,
      path: `items/f${index}.txt`,
      bytes: 1,
      sha256: REV_ONE,
      file: new Blob(["a"]),
    }));
    await expect(
      buildStateItemsArchive({ itemId: "many-1", files: many, reviewedRedacted: true }),
    ).rejects.toThrow(/1024 file header limit/i);
  });

  it("dispatches application/gzip to the GE bridge and validates the receipt", async () => {
    const seen: { url: string; method?: string; contentType: string | null }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        seen.push({
          url: String(input),
          method: init?.method,
          contentType: new Headers(init?.headers).get("content-type"),
        });
        return new Response(JSON.stringify({ section: "state-items", id: "item-1", revision: REV_ONE }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );

    const receipt = await saveStateItems("item-1", REQ_ONE, new Blob(["gz"]));
    expect(receipt).toEqual({ section: "state-items", id: "item-1", revision: REV_ONE });
    expect(seen).toEqual([
      {
        url: `/api/ge/refinement/eval-artifacts/state-items/item-1/save?request_id=${REQ_ONE}`,
        method: "POST",
        contentType: "application/gzip",
      },
    ]);
  });

  it("treats mismatched or malformed 2xx receipts as retryable DatasetRequestError and enforces 16 MiB cap", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ section: "state-items", id: "wrong-id", revision: REV_ONE }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      ),
    );
    await expect(saveStateItems("item-1", REQ_ONE, new Blob(["gz"]))).rejects.toMatchObject({
      name: DatasetRequestError.name,
      status: 200,
    });

    const oversized = { size: MAX_STATE_ITEMS_COMPRESSED_BYTES + 1 } as Blob;
    await expect(saveStateItems("item-1", REQ_ONE, oversized)).rejects.toThrow(/Compressed archive exceeds/i);
  });
});
