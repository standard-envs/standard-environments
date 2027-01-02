// @vitest-environment node
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex } from "@noble/hashes/utils.js";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DatasetRequestError } from "./dataset-client";
import {
  cancelStatePackUpload,
  hashFileStreaming,
  MAX_STATE_PACK_MANIFEST_BYTES,
  type PickedStatePackFile,
  putStatePackBlob,
  StatePackStagedMismatchError,
  type StatePackUploadSessionRef,
  type StatePackUploadTarget,
  stripSingleRootFolder,
  uploadStagedStatePack,
  validateAndStageStatePackFolder,
  validateSignedPutTarget,
} from "./state-pack-client";

const UPLOAD_ID = "22222222-2222-4222-8222-222222222222";
const REQ_ID = "11111111-1111-4111-8111-111111111111";
const REV_ONE = "a".repeat(64);

/** Compute lowercase SHA-256 hex for test bytes. */
function digestOf(content: string | Uint8Array): string {
  const bytes = typeof content === "string" ? new TextEncoder().encode(content) : content;
  return bytesToHex(sha256(bytes));
}

/** Build a streaming File whose `.arrayBuffer()` optionally throws to prove streaming-only reads. */
function makeStreamFile(
  name: string,
  content: string | Uint8Array,
  options: { readonly chunkSize?: number; readonly forbidArrayBuffer?: boolean } = {},
): File {
  const bytes = typeof content === "string" ? new TextEncoder().encode(content) : content;
  const copy = new Uint8Array(bytes.byteLength);
  copy.set(bytes);
  const chunkSize = options.chunkSize ?? Math.max(1, Math.ceil(copy.byteLength / 3));
  const file = new File([copy], name, { type: "application/octet-stream" });
  Object.defineProperty(file, "stream", {
    value: () =>
      new ReadableStream<Uint8Array>({
        start(controller) {
          for (let offset = 0; offset < copy.byteLength; offset += chunkSize) {
            controller.enqueue(copy.subarray(offset, Math.min(copy.byteLength, offset + chunkSize)));
          }
          controller.close();
        },
      }),
  });
  if (options.forbidArrayBuffer) {
    Object.defineProperty(file, "arrayBuffer", {
      value: () => {
        throw new Error(`arrayBuffer() must not be called on ${name}`);
      },
    });
  }
  return file;
}

/** Create a complete valid State Pack folder input. */
function makePackPicked(
  over: {
    readonly rootName?: string;
    readonly packId?: string;
    readonly sanitized?: unknown;
    readonly includeInnerManifest?: boolean;
    readonly extraFiles?: readonly PickedStatePackFile[];
    readonly mutateManifest?: (manifest: Record<string, unknown>) => void;
    readonly rawManifestOverride?: string | Uint8Array;
    readonly historyBytes?: Uint8Array;
    readonly forbidPayloadArrayBuffer?: boolean;
  } = {},
) {
  const root = over.rootName ?? "state-packs-demo-pack";
  const packId = over.packId ?? "demo-pack";
  const board = '{"issues":[]}';
  const history = over.historyBytes ?? new Uint8Array([0x50, 0x41, 0x43, 0x4b, 1, 2, 3, 4, 5, 6, 7, 8]);
  const initialState = '{"repo":"example/shop"}';
  const shallow = "0".repeat(40) + "\n";
  const doneSh = "#!/bin/sh\necho done\n";

  const filesTable: Record<string, { bytes: number; sha256: string }> = {
    "initial_state/board.json": { bytes: new TextEncoder().encode(board).byteLength, sha256: digestOf(board) },
    "initial_state/history.pack": { bytes: history.byteLength, sha256: digestOf(history) },
    "initial_state/initial-state.json": {
      bytes: new TextEncoder().encode(initialState).byteLength,
      sha256: digestOf(initialState),
    },
    "initial_state/shallow": { bytes: new TextEncoder().encode(shallow).byteLength, sha256: digestOf(shallow) },
  };
  let innerManifestText: string | undefined;
  if (over.includeInnerManifest) {
    innerManifestText = JSON.stringify({
      save_id: "save-1",
      git_history: "history.pack",
      files: {
        "board.json": filesTable["initial_state/board.json"]!.sha256,
        "history.pack": filesTable["initial_state/history.pack"]!.sha256,
        "initial-state.json": filesTable["initial_state/initial-state.json"]!.sha256,
        shallow: filesTable["initial_state/shallow"]!.sha256,
      },
    });
    filesTable["initial_state/manifest.json"] = {
      bytes: new TextEncoder().encode(innerManifestText).byteLength,
      sha256: digestOf(innerManifestText),
    };
  }
  const manifest: Record<string, unknown> = {
    schema_version: 1,
    id: packId,
    name: "Demo Pack",
    gym: "shop",
    project: "checkout",
    save_id: "save-1",
    privacy: { sanitized: over.sanitized !== undefined ? over.sanitized : true, tier: "shared", redacted: true },
    files: filesTable,
    scenario_files: {
      "scenario/done.sh": { bytes: new TextEncoder().encode(doneSh).byteLength, sha256: digestOf(doneSh) },
    },
  };
  over.mutateManifest?.(manifest);
  const manifestBody = over.rawManifestOverride ?? JSON.stringify(manifest, null, 2);
  const forbid = over.forbidPayloadArrayBuffer ?? true;
  const picked: PickedStatePackFile[] = [
    { path: `${root}/state-pack.json`, file: makeStreamFile("state-pack.json", manifestBody) },
    { path: `${root}/initial_state/board.json`, file: makeStreamFile("board.json", board, { forbidArrayBuffer: forbid }) },
    { path: `${root}/initial_state/history.pack`, file: makeStreamFile("history.pack", history, { chunkSize: 4, forbidArrayBuffer: forbid }) },
    {
      path: `${root}/initial_state/initial-state.json`,
      file: makeStreamFile("initial-state.json", initialState, { forbidArrayBuffer: forbid }),
    },
    { path: `${root}/initial_state/shallow`, file: makeStreamFile("shallow", shallow, { forbidArrayBuffer: forbid }) },
    { path: `${root}/scenario/done.sh`, file: makeStreamFile("done.sh", doneSh, { forbidArrayBuffer: forbid }) },
    ...(innerManifestText
      ? [{ path: `${root}/initial_state/manifest.json`, file: makeStreamFile("manifest.json", innerManifestText) }]
      : []),
    ...(over.extraFiles ?? []),
  ];
  return { picked, manifest, historyDigest: digestOf(history), historyBytes: history.byteLength };
}

/** Build a valid signed GCS PUT target for testing. */
function makeTarget(digest: string, bytes: number, over: Partial<StatePackUploadTarget> = {}): StatePackUploadTarget {
  return {
    sha256: digest,
    bytes,
    method: "PUT",
    url: `https://storage.googleapis.com/refinement-bucket/state-pack-uploads/owner_1/${UPLOAD_ID}/${digest}?X-Goog-Signature=secret-sig`,
    headers: {
      "Content-Type": "application/octet-stream",
      "x-goog-content-length-range": `${bytes},${bytes}`,
      "x-goog-if-generation-match": "0",
    },
    expires_at: new Date(Date.now() + 300_000).toISOString(),
    ...over,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("state-pack-client local validation and streaming hashing", () => {
  it("strips only the single selected folder root, hashes via File.stream() without arrayBuffer, and reports chunk progress", async () => {
    const { picked } = makePackPicked({ includeInnerManifest: true, forbidPayloadArrayBuffer: true });
    const progressEvents: number[] = [];

    const staged = await validateAndStageStatePackFolder(picked, {
      onHashProgress: (progress) => progressEvents.push(progress.totalBytesRead),
    });

    expect(staged.packId).toBe("demo-pack");
    expect(staged.rootName).toBe("state-packs-demo-pack");
    expect(staged.entries.map((entry) => entry.path)).toEqual([
      "initial_state/board.json",
      "initial_state/history.pack",
      "initial_state/initial-state.json",
      "initial_state/manifest.json",
      "initial_state/shallow",
      "scenario/done.sh",
    ]);
    expect(progressEvents.length).toBeGreaterThan(staged.entries.length);
    expect(progressEvents.at(-1)).toBe(staged.totalBytes);
  });

  it("uses the Web Worker protocol when Worker is available and terminates on abort", async () => {
    const posted: unknown[] = [];
    const terminated = vi.fn();

    class FakeWorker {
      onmessage: ((event: MessageEvent) => void) | null = null;
      onerror: ((event: unknown) => void) | null = null;
      postMessage(msg: { type: string; id: number; file?: Blob }) {
        posted.push(msg);
        if (msg.type === "hash") {
          queueMicrotask(() => {
            this.onmessage?.({ data: { type: "progress", id: msg.id, bytesRead: 4, totalBytes: 8 } } as MessageEvent);
            this.onmessage?.({
              data: { type: "done", id: msg.id, bytes: 8, sha256: "f".repeat(64) },
            } as MessageEvent);
          });
        }
      }
      terminate() {
        terminated();
      }
    }

    vi.stubGlobal("Worker", FakeWorker);
    const chunks: number[] = [];
    const result = await hashFileStreaming(makeStreamFile("a.bin", "12345678"), (bytes) => chunks.push(bytes));
    expect(result).toEqual({ bytes: 8, sha256: "f".repeat(64) });
    expect(chunks).toEqual([4]);
    expect(terminated).toHaveBeenCalledTimes(1);

    const controller = new AbortController();
    class HangingWorker {
      onmessage: ((event: MessageEvent) => void) | null = null;
      onerror: ((event: unknown) => void) | null = null;
      postMessage(msg: { type: string; id: number }) {
        posted.push(msg);
        if (msg.type === "hash") controller.abort();
      }
      terminate() {
        terminated();
      }
    }
    vi.stubGlobal("Worker", HangingWorker);
    await expect(
      hashFileStreaming(makeStreamFile("b.bin", "12345678"), () => {}, controller.signal),
    ).rejects.toMatchObject({ name: "AbortError" });
    expect(terminated).toHaveBeenCalledTimes(2);
  });

  it("rejects ambiguous roots, loose files, nested wrapper folders, .tar.gz archives, duplicates, extra files, and unsanitized manifests", async () => {
    const tarFile = makeStreamFile("pack.tar.gz", "fake-tar");
    expect(() => stripSingleRootFolder([{ path: "pack.tar.gz", file: tarFile }])).toThrow(/Extract the archive locally/i);

    const loose = makeStreamFile("state-pack.json", "{}");
    expect(() => stripSingleRootFolder([{ path: "state-pack.json", file: loose }])).toThrow(/loose file/i);

    expect(() =>
      stripSingleRootFolder([
        { path: "pack-a/state-pack.json", file: loose },
        { path: "pack-b/state-pack.json", file: loose },
      ]),
    ).toThrow(/Ambiguous folder selection/i);

    const { picked: nested } = makePackPicked({ rootName: "outer/demo-pack" });
    await expect(validateAndStageStatePackFolder(nested)).rejects.toThrow(/Missing root state-pack\.json/i);

    const { picked: unsanitized } = makePackPicked({ sanitized: false });
    await expect(validateAndStageStatePackFolder(unsanitized)).rejects.toThrow(/privacy\.sanitized set to true/i);

    const { picked: withExtra } = makePackPicked({
      extraFiles: [{ path: "state-packs-demo-pack/initial_state/extra.txt", file: makeStreamFile("extra.txt", "x") }],
    });
    await expect(validateAndStageStatePackFolder(withExtra)).rejects.toThrow(/Undeclared extra file/i);

    const { picked: withCaseDup } = makePackPicked({
      extraFiles: [{ path: "state-packs-demo-pack/initial_state/Board.json", file: makeStreamFile("Board.json", "{}") }],
    });
    await expect(validateAndStageStatePackFolder(withCaseDup)).rejects.toThrow(/Duplicate path/i);

    const { picked: badHash } = makePackPicked({
      mutateManifest: (m) => {
        const files = m.files as Record<string, { bytes: number; sha256: string }>;
        files["initial_state/shallow"] = { bytes: files["initial_state/shallow"]!.bytes, sha256: "f".repeat(64) };
      },
    });
    await expect(validateAndStageStatePackFolder(badHash)).rejects.toThrow(/SHA-256 mismatch/i);

    const { picked: conflictingDigestSize } = makePackPicked({
      mutateManifest: (m) => {
        const files = m.files as Record<string, { bytes: number; sha256: string }>;
        const scenario = m.scenario_files as Record<string, { bytes: number; sha256: string }>;
        scenario["scenario/done.sh"] = { bytes: 999, sha256: files["initial_state/board.json"]!.sha256 };
      },
    });
    await expect(validateAndStageStatePackFolder(conflictingDigestSize)).rejects.toThrow(/Conflicting byte lengths/i);

    const { picked: badSchema } = makePackPicked({
      mutateManifest: (m) => {
        m.schema_version = 2;
      },
    });
    await expect(validateAndStageStatePackFolder(badSchema)).rejects.toThrow(/schema_version 1/i);

    const { picked: badJson } = makePackPicked({ rawManifestOverride: "{broken" });
    await expect(validateAndStageStatePackFolder(badJson)).rejects.toThrow(/not valid JSON/i);

    const { picked: badUtf8 } = makePackPicked({ rawManifestOverride: new Uint8Array([0xff, 0xfe]) });
    await expect(validateAndStageStatePackFolder(badUtf8)).rejects.toThrow(/not valid UTF-8/i);

    const hugeManifest = makeStreamFile("state-pack.json", "a".repeat(MAX_STATE_PACK_MANIFEST_BYTES + 1));
    await expect(
      validateAndStageStatePackFolder([{ path: "demo-pack/state-pack.json", file: hugeManifest }]),
    ).rejects.toThrow(/limit/i);
  });

  it("rejects mismatched optional initial_state/manifest.json", async () => {
    const { picked } = makePackPicked({ includeInnerManifest: true });
    const badInner = picked.map((item) =>
      item.path.endsWith("initial_state/manifest.json")
        ? {
            ...item,
            file: makeStreamFile(
              "manifest.json",
              JSON.stringify({ save_id: "wrong-save", git_history: "history.pack", files: {} }),
            ),
          }
        : item,
    );
    // Align declared size/hash with badInner so inner manifest validation itself runs.
    const innerFile = badInner.find((i) => i.path.endsWith("initial_state/manifest.json"))!.file;
    const innerBytes = new TextEncoder().encode(
      JSON.stringify({ save_id: "wrong-save", git_history: "history.pack", files: {} }),
    );
    const fixed = badInner.map((item) => {
      if (!item.path.endsWith("state-pack.json")) return item;
      const base = makePackPicked({ includeInnerManifest: true }).manifest;
      (base.files as Record<string, { bytes: number; sha256: string }>)["initial_state/manifest.json"] = {
        bytes: innerFile.size,
        sha256: digestOf(innerBytes),
      };
      return { ...item, file: makeStreamFile("state-pack.json", JSON.stringify(base)) };
    });
    await expect(validateAndStageStatePackFolder(fixed)).rejects.toThrow(/save_id does not match/i);
  });
});

describe("state-pack-client signed PUT validation and direct upload protocol", () => {
  it("validates exact GCS origin, staging path shape, session, digest, size, method, and header set without leaking URLs", async () => {
    const digest = "b".repeat(64);
    const expected = { uploadId: UPLOAD_ID, sha256: digest, bytes: 12 };
    const good = makeTarget(digest, 12);
    expect(validateSignedPutTarget(good, expected)).toEqual({
      "Content-Type": "application/octet-stream",
      "x-goog-content-length-range": "12,12",
      "x-goog-if-generation-match": "0",
    });

    const badHost = makeTarget(digest, 12, {
      url: `https://evil.example/refinement-bucket/state-pack-uploads/owner_1/${UPLOAD_ID}/${digest}?X-Goog-Signature=SECRET_TOKEN`,
    });
    let thrownMessage = "";
    try {
      validateSignedPutTarget(badHost, expected);
    } catch (err) {
      thrownMessage = err instanceof Error ? err.message : "";
    }
    expect(thrownMessage).toMatch(/storage\.googleapis\.com/i);
    expect(thrownMessage).not.toContain("SECRET_TOKEN");

    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);
    await expect(putStatePackBlob(badHost, expected, makeStreamFile("h.pack", "123456789012"))).rejects.toThrow(
      /storage\.googleapis\.com/i,
    );
    expect(fetchSpy).not.toHaveBeenCalled();

    expect(() =>
      validateSignedPutTarget(
        makeTarget(digest, 12, {
          url: `https://storage.googleapis.com/refinement-bucket/other-prefix/owner_1/${UPLOAD_ID}/${digest}`,
        }),
        expected,
      ),
    ).toThrow(/unexpected storage staging path/i);

    expect(() =>
      validateSignedPutTarget(
        makeTarget(digest, 12, {
          headers: {
            "Content-Type": "application/octet-stream",
            "x-goog-content-length-range": "12,12",
            "x-goog-if-generation-match": "0",
            Authorization: "Bearer leaked",
          },
        }),
        expected,
      ),
    ).toThrow(/unexpected storage header set/i);
  });

  it("handles expired target refresh, 412 ambiguity, upload_incomplete retargeting, and credential isolation", async () => {
    const { picked, historyDigest, historyBytes } = makePackPicked();
    const staged = await validateAndStageStatePackFolder(picked);
    const boardEntry = staged.entries.find((e) => e.path === "initial_state/board.json")!;

    let targetCalls = 0;
    let finalizeCalls = 0;
    const putRecords: { url: string; init: RequestInit }[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/uploads?request_id=")) {
          return new Response(
            JSON.stringify({
              upload_id: UPLOAD_ID,
              expires_at: new Date(Date.now() + 300_000).toISOString(),
              revision: REV_ONE,
              needed: [{ sha256: historyDigest, bytes: historyBytes }],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url.includes(`/uploads/${UPLOAD_ID}/target?`)) {
          targetCalls += 1;
          const body = JSON.parse(String(init?.body)) as { sha256: string };
          const bytes = body.sha256 === historyDigest ? historyBytes : boardEntry.bytes;
          // Also verify a skewed client clock (expires_at in the past) still attempts PUT rather than refusing locally.
          const expiresAt =
            targetCalls === 1 ? new Date(Date.now() - 60_000).toISOString() : new Date(Date.now() + 300_000).toISOString();
          return new Response(JSON.stringify(makeTarget(body.sha256, bytes, { expires_at: expiresAt })), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url.startsWith("https://storage.googleapis.com/")) {
          putRecords.push({ url, init: init ?? {} });
          // First PUT returns 403 -> refresh once; second PUT returns 412 (ambiguous); third PUT (retargeted board.json) returns 200.
          const status = putRecords.length === 1 ? 403 : putRecords.length === 2 ? 412 : 200;
          return new Response(null, { status });
        }
        if (url.endsWith(`/uploads/${UPLOAD_ID}/finalize`)) {
          finalizeCalls += 1;
          if (finalizeCalls === 1) {
            return new Response(
              JSON.stringify({
                detail: {
                  error: "upload_incomplete",
                  needed: [{ sha256: boardEntry.sha256, bytes: boardEntry.bytes }],
                },
              }),
              { status: 409, headers: { "Content-Type": "application/json" } },
            );
          }
          return new Response(
            JSON.stringify({ section: "state-packs", id: "demo-pack", revision: REV_ONE }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const result = await uploadStagedStatePack({ staged, session: { requestId: REQ_ID } });
    expect(result.receipt).toEqual({ section: "state-packs", id: "demo-pack", revision: REV_ONE });
    expect(result.uploadedCount).toBe(2);
    expect(result.skippedCount).toBe(3);
    expect(targetCalls).toBe(3); // 1 initial + 1 refreshed after 403 + 1 retargeted for board.json
    expect(putRecords).toHaveLength(3);
    for (const put of putRecords) {
      expect(put.init.method).toBe("PUT");
      expect(put.init.credentials).toBe("omit");
      expect(put.init.redirect).toBe("error");
      expect(put.init.referrerPolicy).toBe("no-referrer");
      expect(put.init.body).toBeInstanceOf(File);
    }
  });

  it("recovers lost commit on retry with the same request_id and upload_id without re-uploading", async () => {
    const { picked, historyDigest, historyBytes } = makePackPicked();
    const staged = await validateAndStageStatePackFolder(picked);
    let finalizeCalls = 0;
    let putCalls = 0;
    let savedSession: StatePackUploadSessionRef | undefined;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/uploads?request_id=")) {
          return new Response(
            JSON.stringify({
              upload_id: UPLOAD_ID,
              expires_at: new Date(Date.now() + 300_000).toISOString(),
              revision: REV_ONE,
              needed: [{ sha256: historyDigest, bytes: historyBytes }],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url.includes(`/uploads/${UPLOAD_ID}/target?`)) {
          return new Response(JSON.stringify(makeTarget(historyDigest, historyBytes)), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url.startsWith("https://storage.googleapis.com/")) {
          putCalls += 1;
          return new Response(null, { status: 200 });
        }
        if (url.endsWith(`/uploads/${UPLOAD_ID}/finalize`)) {
          finalizeCalls += 1;
          if (finalizeCalls === 1) {
            return new Response(JSON.stringify({ detail: "unavailable" }), {
              status: 503,
              headers: { "Content-Type": "application/json" },
            });
          }
          return new Response(
            JSON.stringify({ section: "state-packs", id: "demo-pack", revision: REV_ONE }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    await expect(
      uploadStagedStatePack({
        staged,
        session: { requestId: REQ_ID },
        onSession: (s) => {
          savedSession = s;
        },
      }),
    ).rejects.toBeInstanceOf(DatasetRequestError);
    expect(savedSession?.uploadId).toBe(UPLOAD_ID);
    expect(savedSession?.uploadedDigests).toEqual([historyDigest]);
    expect(savedSession?.reusedDigests).toHaveLength(4);
    expect(putCalls).toBe(1);

    const resumedStatuses: Record<string, string>[] = [];
    const recovered = await uploadStagedStatePack({
      staged,
      session: savedSession,
      onProgress: (p) => {
        if (p.digestStatus) resumedStatuses.push({ ...p.digestStatus });
      },
    });
    expect(recovered.receipt).toEqual({ section: "state-packs", id: "demo-pack", revision: REV_ONE });
    expect(recovered.uploadedCount).toBe(1);
    expect(recovered.skippedCount).toBe(4);
    expect(resumedStatuses[0]?.[historyDigest]).toBe("uploaded");
    expect(putCalls).toBe(1); // Did not re-upload already staged file.
    expect(finalizeCalls).toBe(2);
  });

  it("cancels and requires a fresh UUID on 422 staged verification failure, and handles cancel-vs-commit race", async () => {
    const { picked, historyDigest, historyBytes } = makePackPicked();
    const staged = await validateAndStageStatePackFolder(picked);
    const cancelledCalls: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/uploads?request_id=")) {
          return new Response(
            JSON.stringify({
              upload_id: UPLOAD_ID,
              expires_at: new Date(Date.now() + 300_000).toISOString(),
              revision: REV_ONE,
              needed: [{ sha256: historyDigest, bytes: historyBytes }],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url.includes(`/uploads/${UPLOAD_ID}/target?`)) {
          return new Response(JSON.stringify(makeTarget(historyDigest, historyBytes)), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url.startsWith("https://storage.googleapis.com/")) {
          return new Response(null, { status: 200 });
        }
        if (url.endsWith(`/uploads/${UPLOAD_ID}/finalize`)) {
          return new Response(JSON.stringify({ detail: "bad_request" }), {
            status: 422,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url.endsWith(`/uploads/${UPLOAD_ID}/cancel`)) {
          cancelledCalls.push(url);
          return new Response(JSON.stringify({ cancelled: true }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    await expect(uploadStagedStatePack({ staged, session: { requestId: REQ_ID } })).rejects.toBeInstanceOf(
      StatePackStagedMismatchError,
    );
    expect(cancelledCalls).toHaveLength(1);

    // Cancel when commit already won returns the saved receipt.
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ section: "state-packs", id: "demo-pack", revision: REV_ONE }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      ),
    );
    const race = await cancelStatePackUpload("demo-pack", UPLOAD_ID, REQ_ID);
    expect(race).toEqual({
      kind: "receipt",
      receipt: { section: "state-packs", id: "demo-pack", revision: REV_ONE },
    });
  });
});
