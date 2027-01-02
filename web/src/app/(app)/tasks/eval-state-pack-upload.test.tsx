import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex } from "@noble/hashes/utils.js";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { EvalStatePackUpload } from "./eval-state-pack-upload";

const USER = "user-owner-1";
const UPLOAD_ID = "22222222-2222-4222-8222-222222222222";
const REV_ONE = "a".repeat(64);

/** Compute SHA-256 hex digest for fixture bytes. */
function digestOf(content: string | Uint8Array): string {
  const bytes = typeof content === "string" ? new TextEncoder().encode(content) : content;
  return bytesToHex(sha256(bytes));
}

/** Build a File whose `.stream()` yields deterministic chunks in jsdom. */
function makeStreamFile(name: string, content: string | Uint8Array, webkitRelativePath = ""): File {
  const bytes = typeof content === "string" ? new TextEncoder().encode(content) : content;
  const copy = new Uint8Array(bytes.byteLength);
  copy.set(bytes);
  const file = new File([copy], name, { type: "application/octet-stream" });
  Object.defineProperty(file, "stream", {
    value: () =>
      new ReadableStream<Uint8Array>({
        start(controller) {
          const mid = Math.max(1, Math.floor(copy.byteLength / 2));
          if (copy.byteLength > 0) {
            controller.enqueue(copy.subarray(0, mid));
            if (mid < copy.byteLength) controller.enqueue(copy.subarray(mid));
          }
          controller.close();
        },
      }),
  });
  if (webkitRelativePath) {
    Object.defineProperty(file, "webkitRelativePath", { value: webkitRelativePath });
  }
  return file;
}

/** Build a FileSystemEntry tree with configurable `readEntries` batch size. */
function makeDroppedFolder(rootName: string, files: Readonly<Record<string, File>>, batchSize = 100) {
  const byDir = new Map<string, { path: string; file: File }[]>();
  for (const [rel, file] of Object.entries(files)) {
    const slash = rel.indexOf("/");
    const dir = slash >= 0 ? rel.slice(0, slash) : "";
    const list = byDir.get(dir) ?? [];
    list.push({ path: `/${rootName}/${rel}`, file });
    byDir.set(dir, list);
  }
  const makeFileEntry = (fullPath: string, file: File) => ({
    isFile: true,
    isDirectory: false,
    name: file.name,
    fullPath,
    file: (ok: (f: File) => void) => ok(file),
  });
  const makeDirEntry = (fullPath: string, name: string, children: unknown[]) => ({
    isFile: false,
    isDirectory: true,
    name,
    fullPath,
    createReader: () => {
      let offset = 0;
      return {
        readEntries: (ok: (batch: unknown[]) => void) => {
          const slice = children.slice(offset, offset + batchSize);
          offset += slice.length;
          ok(slice);
        },
      };
    },
  });
  const rootChildren: unknown[] = [];
  for (const [dir, list] of byDir.entries()) {
    if (dir === "") {
      for (const item of list) rootChildren.push(makeFileEntry(item.path, item.file));
    } else {
      rootChildren.push(
        makeDirEntry(
          `/${rootName}/${dir}`,
          dir,
          list.map((item) => makeFileEntry(item.path, item.file)),
        ),
      );
    }
  }
  const rootEntry = makeDirEntry(`/${rootName}`, rootName, rootChildren);
  return {
    items: [{ kind: "file", webkitGetAsEntry: () => rootEntry }],
    files: [],
  };
}

/** Build a complete sanitized State Pack folder fixture. */
function makeValidPackFixture(packId = "demo-pack", over: { readonly sanitized?: boolean } = {}) {
  const board = '{"issues":[]}';
  const history = new Uint8Array([0x50, 0x41, 0x43, 0x4b, 0x00, 0x00, 0x00, 0x02]);
  const initialState = '{"repo":"example/shop"}';
  const shallow = "0".repeat(40) + "\n";
  const doneSh = "#!/bin/sh\necho ok\n";

  const manifest = {
    schema_version: 1,
    id: packId,
    name: "Demo Pack",
    gym: "shop",
    project: "checkout",
    save_id: "save-1",
    privacy: { sanitized: over.sanitized ?? true, tier: "shared", contains_db_dump: false },
    files: {
      "initial_state/board.json": { bytes: new TextEncoder().encode(board).byteLength, sha256: digestOf(board) },
      "initial_state/history.pack": { bytes: history.byteLength, sha256: digestOf(history) },
      "initial_state/initial-state.json": {
        bytes: new TextEncoder().encode(initialState).byteLength,
        sha256: digestOf(initialState),
      },
      "initial_state/shallow": { bytes: new TextEncoder().encode(shallow).byteLength, sha256: digestOf(shallow) },
    },
    scenario_files: {
      "scenario/done.sh": { bytes: new TextEncoder().encode(doneSh).byteLength, sha256: digestOf(doneSh) },
    },
  };
  const manifestText = JSON.stringify(manifest, null, 2);
  const files: Record<string, File> = {
    "state-pack.json": makeStreamFile("state-pack.json", manifestText, `${packId}/state-pack.json`),
    "initial_state/board.json": makeStreamFile("board.json", board, `${packId}/initial_state/board.json`),
    "initial_state/history.pack": makeStreamFile("history.pack", history, `${packId}/initial_state/history.pack`),
    "initial_state/initial-state.json": makeStreamFile(
      "initial-state.json",
      initialState,
      `${packId}/initial_state/initial-state.json`,
    ),
    "initial_state/shallow": makeStreamFile("shallow", shallow, `${packId}/initial_state/shallow`),
    "scenario/done.sh": makeStreamFile("done.sh", doneSh, `${packId}/scenario/done.sh`),
  };
  return { manifest, files, historyDigest: digestOf(history), historyBytes: history.byteLength };
}

function wrap(node: ReactNode, client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  return {
    client,
    ...render(<QueryClientProvider client={client}>{node}</QueryClientProvider>),
  };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("EvalStatePackUpload", () => {
  it("folder drop uploads only a missing file and selects the returned revision", async () => {
    const user = userEvent.setup();
    const fixture = makeValidPackFixture("demo-pack");
    const putCalls: { url: string; init: RequestInit }[] = [];
    const targetUrl = `https://storage.googleapis.com/refinement-bucket/state-pack-uploads/owner_1/${UPLOAD_ID}/${fixture.historyDigest}?X-Goog-Signature=signed-secret`;
    const expiresAt = new Date(Date.now() + 300_000).toISOString();

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/refinement/eval-artifacts/state-packs/demo-pack/uploads?")) {
          return new Response(
            JSON.stringify({
              upload_id: UPLOAD_ID,
              expires_at: expiresAt,
              revision: REV_ONE,
              needed: [{ sha256: fixture.historyDigest, bytes: fixture.historyBytes }],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url.includes(`/uploads/${UPLOAD_ID}/target?`)) {
          return new Response(
            JSON.stringify({
              sha256: fixture.historyDigest,
              bytes: fixture.historyBytes,
              method: "PUT",
              url: targetUrl,
              headers: {
                "Content-Type": "application/octet-stream",
                "x-goog-content-length-range": `${fixture.historyBytes},${fixture.historyBytes}`,
                "x-goog-if-generation-match": "0",
              },
              expires_at: expiresAt,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url === targetUrl) {
          putCalls.push({ url, init: init ?? {} });
          return new Response(null, { status: 200 });
        }
        if (url.endsWith(`/uploads/${UPLOAD_ID}/finalize`)) {
          return new Response(
            JSON.stringify({ section: "state-packs", id: "demo-pack", revision: REV_ONE }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const onSaved = vi.fn();
    const { client } = wrap(<EvalStatePackUpload userId={USER} onSaved={onSaved} />);

    const region = screen.getByRole("region", { name: "Upload state pack folder" });
    fireEvent.drop(region, { dataTransfer: makeDroppedFolder("demo-pack", fixture.files) });

    // Review shows paths, sizes, sanitized review, and a single browse-and-pull-only chip without an explanatory caption.
    const uploadButton = await screen.findByRole("button", { name: "Upload state pack" });
    expect(screen.getByText("initial_state/history.pack")).toBeInTheDocument();
    expect(screen.getByText("Sanitized declared")).toBeInTheDocument();
    expect(screen.getAllByText("Browse & pull only")).toHaveLength(1);
    expect(screen.queryByText(/Verified locally before transfer/i)).not.toBeInTheDocument();
    expect(putCalls).toHaveLength(0);

    await user.click(uploadButton);

    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledWith({ section: "state-packs", id: "demo-pack" });
    });
    expect(putCalls).toHaveLength(1);
    expect(putCalls[0]!.init.method).toBe("PUT");
    expect(putCalls[0]!.init.credentials).toBe("omit");
    expect(putCalls[0]!.init.redirect).toBe("error");
    expect(screen.getByText(/Skipped 4 reused files/)).toBeInTheDocument();
    expect(
      screen.getByText(`se eval pull 'state-packs' 'demo-pack' --revision '${REV_ONE}'`),
    ).toBeInTheDocument();

    // Signed URLs must never be cached in React Query.
    const cacheDump = JSON.stringify(client.getQueryCache().getAll().map((q) => q.state.data));
    expect(cacheDump).not.toContain("signed-secret");
  });

  it("supports directory picker parity and multiple readEntries directory batches", async () => {
    const user = userEvent.setup();
    const fixture = makeValidPackFixture("picker-pack");
    const targetUrl = `https://storage.googleapis.com/refinement-bucket/state-pack-uploads/owner_1/${UPLOAD_ID}/${fixture.historyDigest}?X-Goog-Signature=sig`;
    const expiresAt = new Date(Date.now() + 300_000).toISOString();

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/uploads?request_id=")) {
          return new Response(
            JSON.stringify({
              upload_id: UPLOAD_ID,
              expires_at: expiresAt,
              revision: REV_ONE,
              needed: [{ sha256: fixture.historyDigest, bytes: fixture.historyBytes }],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url.includes("/target?")) {
          return new Response(
            JSON.stringify({
              sha256: fixture.historyDigest,
              bytes: fixture.historyBytes,
              method: "PUT",
              url: targetUrl,
              headers: {
                "Content-Type": "application/octet-stream",
                "x-goog-content-length-range": `${fixture.historyBytes},${fixture.historyBytes}`,
                "x-goog-if-generation-match": "0",
              },
              expires_at: expiresAt,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url === targetUrl) return new Response(null, { status: 200 });
        if (url.endsWith("/finalize")) {
          return new Response(JSON.stringify({ section: "state-packs", id: "picker-pack", revision: REV_ONE }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const onSaved = vi.fn();
    wrap(<EvalStatePackUpload userId={USER} onSaved={onSaved} />);

    // First verify multi-batch directory drop (batchSize = 1 forces multiple readEntries calls per folder).
    const region = screen.getByRole("region", { name: "Upload state pack folder" });
    fireEvent.drop(region, { dataTransfer: makeDroppedFolder("picker-pack", fixture.files, 1) });
    expect(await screen.findByText("picker-pack")).toBeInTheDocument();

    // Clear via keyboard-focusable Clear button and test directory picker parity.
    await user.click(screen.getByRole("button", { name: "Clear" }));
    const input = screen.getByLabelText("State pack folder input") as HTMLInputElement;
    fireEvent.change(input, { target: { files: Object.values(fixture.files) } });

    const uploadButton = await screen.findByRole("button", { name: "Upload state pack" });
    uploadButton.focus();
    await user.keyboard("{Enter}");

    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledWith({ section: "state-packs", id: "picker-pack" });
    });
  });

  it("refuses malformed or unsanitized folders before any network transfer", async () => {
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);
    const fixture = makeValidPackFixture("unsanitized-pack", { sanitized: false });

    wrap(<EvalStatePackUpload userId={USER} onSaved={vi.fn()} />);
    const region = screen.getByRole("region", { name: "Upload state pack folder" });
    fireEvent.drop(region, { dataTransfer: makeDroppedFolder("unsanitized-pack", fixture.files) });

    expect(await screen.findByRole("alert")).toHaveTextContent(/privacy\.sanitized set to true/i);
    expect(screen.queryByRole("button", { name: "Upload state pack" })).not.toBeInTheDocument();
    expect(fetchSpy).not.toHaveBeenCalled();

    // Staging a valid pack then dropping an unreadable folder must clear the previous staged pack.
    const valid = makeValidPackFixture("staged-first");
    fireEvent.drop(region, { dataTransfer: makeDroppedFolder("staged-first", valid.files) });
    expect(await screen.findByRole("button", { name: "Upload state pack" })).toBeInTheDocument();
    fireEvent.drop(region, {
      dataTransfer: {
        items: [{ kind: "file", webkitGetAsEntry: () => null, getAsFile: () => null }],
        files: [],
      },
    });
    expect(await screen.findByRole("alert")).toHaveTextContent(/Could not read one of the dropped items/i);
    expect(screen.queryByRole("button", { name: "Upload state pack" })).not.toBeInTheDocument();
  });

  it("handles cancellation during upload, session expiry reset, 409 conflict, and lost-commit retry", async () => {
    const user = userEvent.setup();
    const fixture = makeValidPackFixture("recover-pack");
    const targetUrl = `https://storage.googleapis.com/refinement-bucket/state-pack-uploads/owner_1/${UPLOAD_ID}/${fixture.historyDigest}?X-Goog-Signature=sig`;
    const expiresAt = new Date(Date.now() + 300_000).toISOString();

    let mode: "hang-put" | "expire" | "conflict" | "lost-commit" = "hang-put";
    let finalizeAttempts = 0;
    const cancelCalls: string[] = [];
    const seenRequestIds: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/uploads?request_id=")) {
          const reqId = new URL(url, "http://localhost").searchParams.get("request_id") ?? "";
          seenRequestIds.push(reqId);
          if (mode === "conflict") {
            return new Response(JSON.stringify({ detail: "artifact_conflict" }), {
              status: 409,
              headers: { "Content-Type": "application/json" },
            });
          }
          return new Response(
            JSON.stringify({
              upload_id: UPLOAD_ID,
              expires_at: expiresAt,
              revision: REV_ONE,
              needed: [{ sha256: fixture.historyDigest, bytes: fixture.historyBytes }],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url.includes("/target?")) {
          if (mode === "expire") {
            return new Response(JSON.stringify({ detail: "upload_expired" }), {
              status: 409,
              headers: { "Content-Type": "application/json" },
            });
          }
          return new Response(
            JSON.stringify({
              sha256: fixture.historyDigest,
              bytes: fixture.historyBytes,
              method: "PUT",
              url: targetUrl,
              headers: {
                "Content-Type": "application/octet-stream",
                "x-goog-content-length-range": `${fixture.historyBytes},${fixture.historyBytes}`,
                "x-goog-if-generation-match": "0",
              },
              expires_at: expiresAt,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url === targetUrl) {
          if (mode === "hang-put") {
            return new Promise<Response>((_, reject) => {
              init?.signal?.addEventListener("abort", () => {
                reject(new DOMException("Aborted", "AbortError"));
              });
            });
          }
          return new Response(null, { status: 200 });
        }
        if (url.endsWith("/cancel")) {
          cancelCalls.push(url);
          return new Response(JSON.stringify({ cancelled: true }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url.endsWith("/finalize")) {
          finalizeAttempts += 1;
          if (mode === "lost-commit" && finalizeAttempts === 1) {
            return new Response(JSON.stringify({ detail: "unavailable" }), {
              status: 503,
              headers: { "Content-Type": "application/json" },
            });
          }
          return new Response(
            JSON.stringify({ section: "state-packs", id: "recover-pack", revision: REV_ONE }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const onSaved = vi.fn();
    wrap(<EvalStatePackUpload userId={USER} onSaved={onSaved} />);

    const region = screen.getByRole("region", { name: "Upload state pack folder" });
    fireEvent.drop(region, { dataTransfer: makeDroppedFolder("recover-pack", fixture.files) });
    await user.click(await screen.findByRole("button", { name: "Upload state pack" }));

    // 1. Cancel in-flight PUT -> invokes server /cancel.
    const cancelBtn = await screen.findByRole("button", { name: "Cancel" });
    await user.click(cancelBtn);
    await waitFor(() => {
      expect(cancelCalls).toHaveLength(1);
    });
    expect(screen.getByText(/Upload cancelled/i)).toBeInTheDocument();

    // 2. Session expiry resets session and offers Start new upload.
    mode = "expire";
    await user.click(screen.getByRole("button", { name: "Upload state pack" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/session expired/i);
    const freshBtn = screen.getByRole("button", { name: "Start new upload" });

    // 3. Lost commit -> Retry upload reuses session and recovers without reopening.
    mode = "lost-commit";
    await user.click(freshBtn);
    const retryBtn = await screen.findByRole("button", { name: "Retry upload" });
    const reqCountBeforeRetry = seenRequestIds.length;
    await user.click(retryBtn);
    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledWith({ section: "state-packs", id: "recover-pack" });
    });
    expect(seenRequestIds).toHaveLength(reqCountBeforeRetry);

    // 4. 409 artifact_conflict offers Open existing pack without implying overwrite.
    mode = "conflict";
    fireEvent.drop(region, { dataTransfer: makeDroppedFolder("recover-pack", fixture.files) });
    await user.click(await screen.findByRole("button", { name: "Upload state pack" }));
    const openExisting = await screen.findByRole("button", { name: "Open existing pack" });
    await user.click(openExisting);
    expect(onSaved).toHaveBeenCalledWith({ section: "state-packs", id: "recover-pack" });
  });

  it("cancels a late open response after cancel and cancels stale failed sessions on Clear", async () => {
    const user = userEvent.setup();
    const fixture = makeValidPackFixture("race-pack");
    const targetUrl = `https://storage.googleapis.com/refinement-bucket/state-pack-uploads/owner_1/${UPLOAD_ID}/${fixture.historyDigest}?X-Goog-Signature=sig`;
    const expiresAt = new Date(Date.now() + 300_000).toISOString();

    let resolveOpen: ((res: Response) => void) | undefined;
    let failFinalize = false;
    const cancelCalls: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/uploads?request_id=")) {
          if (!failFinalize) {
            return new Promise<Response>((resolve) => {
              resolveOpen = resolve;
            });
          }
          return new Response(
            JSON.stringify({
              upload_id: UPLOAD_ID,
              expires_at: expiresAt,
              revision: REV_ONE,
              needed: [{ sha256: fixture.historyDigest, bytes: fixture.historyBytes }],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url.includes("/target?")) {
          return new Response(
            JSON.stringify({
              sha256: fixture.historyDigest,
              bytes: fixture.historyBytes,
              method: "PUT",
              url: targetUrl,
              headers: {
                "Content-Type": "application/octet-stream",
                "x-goog-content-length-range": `${fixture.historyBytes},${fixture.historyBytes}`,
                "x-goog-if-generation-match": "0",
              },
              expires_at: expiresAt,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url === targetUrl) return new Response(null, { status: 200 });
        if (url.endsWith("/finalize")) {
          return new Response(JSON.stringify({ detail: "unavailable" }), {
            status: 503,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url.endsWith("/cancel")) {
          cancelCalls.push(url);
          return new Response(JSON.stringify({ cancelled: true }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    wrap(<EvalStatePackUpload userId={USER} onSaved={vi.fn()} />);
    const region = screen.getByRole("region", { name: "Upload state pack folder" });
    fireEvent.drop(region, { dataTransfer: makeDroppedFolder("race-pack", fixture.files) });
    await user.click(await screen.findByRole("button", { name: "Upload state pack" }));

    // Cancel while /uploads is still in flight; then /uploads resolves late -> must cancel late uploadId.
    await user.click(await screen.findByRole("button", { name: "Cancel" }));
    resolveOpen?.(
      new Response(
        JSON.stringify({
          upload_id: UPLOAD_ID,
          expires_at: expiresAt,
          revision: REV_ONE,
          needed: [{ sha256: fixture.historyDigest, bytes: fixture.historyBytes }],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    await waitFor(() => expect(cancelCalls).toHaveLength(1));

    // Next attempt fails at finalize leaving an open session; Clear must cancel that server session.
    failFinalize = true;
    await user.click(screen.getByRole("button", { name: "Upload state pack" }));
    await screen.findByRole("button", { name: "Retry upload" });
    await user.click(screen.getByRole("button", { name: "Clear" }));
    await waitFor(() => expect(cancelCalls).toHaveLength(2));
  });

  it("shows storage 403/404 as retryable storage refusal, maps bare 409 upload_incomplete, and cancels open session on unmount", async () => {
    const user = userEvent.setup();
    const fixture = makeValidPackFixture("storage-err-pack");
    const targetUrl = `https://storage.googleapis.com/refinement-bucket/state-pack-uploads/owner_1/${UPLOAD_ID}/${fixture.historyDigest}?X-Goog-Signature=sig`;
    const expiresAt = new Date(Date.now() + 300_000).toISOString();

    let mode: "gcs-403" | "bare-incomplete" = "gcs-403";
    const cancelCalls: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/uploads?request_id=")) {
          return new Response(
            JSON.stringify({
              upload_id: UPLOAD_ID,
              expires_at: expiresAt,
              revision: REV_ONE,
              needed: [{ sha256: fixture.historyDigest, bytes: fixture.historyBytes }],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url.includes("/target?")) {
          return new Response(
            JSON.stringify({
              sha256: fixture.historyDigest,
              bytes: fixture.historyBytes,
              method: "PUT",
              url: targetUrl,
              headers: {
                "Content-Type": "application/octet-stream",
                "x-goog-content-length-range": `${fixture.historyBytes},${fixture.historyBytes}`,
                "x-goog-if-generation-match": "0",
              },
              expires_at: expiresAt,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url === targetUrl) {
          return new Response(null, { status: mode === "gcs-403" ? 403 : 200 });
        }
        if (url.endsWith("/finalize")) {
          return new Response(JSON.stringify({ detail: "upload_incomplete" }), {
            status: 409,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (url.endsWith("/cancel")) {
          cancelCalls.push(url);
          return new Response(JSON.stringify({ cancelled: true }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    const { unmount } = wrap(<EvalStatePackUpload userId={USER} onSaved={vi.fn()} />);
    const region = screen.getByRole("region", { name: "Upload state pack folder" });
    fireEvent.drop(region, { dataTransfer: makeDroppedFolder("storage-err-pack", fixture.files) });
    await user.click(await screen.findByRole("button", { name: "Upload state pack" }));

    // Storage 403 after refresh must show storage refusal with Retry upload, NOT API sign-in refusal.
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/Storage refused the upload target \(HTTP 403\)/i);
    expect(alert).not.toHaveTextContent(/Confirm you are signed in/i);
    const retryBtn = screen.getByRole("button", { name: "Retry upload" });

    // Bare string 409 "upload_incomplete" from finalize stays retryable with session intact.
    mode = "bare-incomplete";
    await user.click(retryBtn);
    expect(await screen.findByRole("alert")).toHaveTextContent(/missing in staging storage/i);
    expect(screen.getByRole("button", { name: "Retry upload" })).toBeInTheDocument();

    // Unmounting while a server upload session is still open sends best-effort /cancel.
    unmount();
    await waitFor(() => expect(cancelCalls).toHaveLength(1));
  });
});
