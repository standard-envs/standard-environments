import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as statusApi from "@/data/refinement-status-client";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { EvalLibrary } from "./eval-library";

const USER = identityStore.PRESETS.contributor.userId;
const REV_ONE = "a".repeat(64);
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(window.location.search),
}));

interface TarMember {
  readonly path: string;
  readonly mode: string;
  readonly bytes: Uint8Array;
}

/** Decode a gzip-compressed ustar archive into its member paths, modes and payloads. */
async function readTarGz(body: BodyInit | null | undefined): Promise<TarMember[]> {
  let compressed: Uint8Array<ArrayBuffer>;
  if (body instanceof Blob) {
    compressed = new Uint8Array(await body.arrayBuffer());
  } else if (body instanceof Uint8Array) {
    const copy = new Uint8Array(body.byteLength);
    copy.set(body);
    compressed = copy;
  } else if (body instanceof ArrayBuffer) {
    compressed = new Uint8Array(body);
  } else {
    throw new Error("Expected binary gzip body");
  }
  const stream = new ReadableStream<Uint8Array<ArrayBuffer>>({
    start(controller) {
      controller.enqueue(compressed);
      controller.close();
    },
  }).pipeThrough(new DecompressionStream("gzip"));
  const raw = new Uint8Array(await new Response(stream).arrayBuffer());
  const readText = (start: number, length: number) =>
    new TextDecoder().decode(raw.subarray(start, start + length)).replace(/\0[\s\S]*$/, "");
  const members: TarMember[] = [];
  for (let offset = 0; offset < raw.length && raw[offset] !== 0;) {
    const prefix = readText(offset + 345, 155);
    const name = readText(offset, 100);
    const mode = readText(offset + 100, 8).trim();
    const size = Number.parseInt(readText(offset + 124, 12).trim(), 8);
    const path = prefix ? `${prefix}/${name}` : name;
    const dataStart = offset + 512;
    members.push({ path, mode, bytes: raw.subarray(dataStart, dataStart + size) });
    offset = dataStart + Math.ceil(size / 512) * 512;
  }
  return members;
}

/** Compute lowercase hex SHA-256 of UTF-8 text. */
async function sha256Text(text: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

/** Mount EvalLibrary at the Saved artifacts view as an authenticated owner. */
function renderArtifacts(url = "/tasks?section=eval-library&view=artifacts") {
  window.history.replaceState({}, "", url);
  const { client, Wrapper } = liveWrapper();
  return { client, ...render(<EvalLibrary userId={USER} />, { wrapper: Wrapper }) };
}

beforeEach(() => {
  vi.spyOn(statusApi, "fetchRefinementStatus").mockResolvedValue({ configured: true });
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.history.replaceState({}, "", "/");
});

it("drops a reviewed CSV, builds artifact.json tar.gz, dispatches save, and selects the saved revision", async () => {
  const csvText = "id,label\n1,alpha\n";
  const csvSha = await sha256Text(csvText);
  let saved = false;
  const postCalls: { url: string; contentType: string | null; body: BodyInit | null | undefined }[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const pathname = url.pathname.replace(/^\/api\/ge/, "");
      if (init?.method === "POST" && pathname === "/refinement/eval-artifacts/state-items/manual-csv-1/save") {
        const headers = new Headers(init.headers);
        postCalls.push({
          url: `${url.pathname}${url.search}`,
          contentType: headers.get("content-type"),
          body: init.body,
        });
        saved = true;
        return new Response(
          JSON.stringify({ section: "state-items", id: "manual-csv-1", revision: REV_ONE }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (pathname === "/refinement/eval-artifacts") {
        const items = saved
          ? [
              {
                section: "state-items",
                id: "manual-csv-1",
                name: "manual-csv-1",
                description: "",
                source: { kind: "manual_upload" },
                updated_at: "2027-01-02T00:10:00Z",
                revision: REV_ONE,
                file_count: 1,
                total_bytes: csvText.length,
                availability: "saved",
                actions: ["preview", "archive"],
              },
            ]
          : [];
        return new Response(
          JSON.stringify({
            format: 1,
            items,
            counts: {
              "eval-plans": 0,
              edd: 0,
              "state-packs": 0,
              "eval-builds": 0,
              "state-items": saved ? 1 : 0,
              total: saved ? 1 : 0,
            },
            next: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (pathname === "/refinement/eval-artifacts/state-items/manual-csv-1") {
        return new Response(
          JSON.stringify({
            schema_version: 1,
            section: "state-items",
            id: "manual-csv-1",
            name: "manual-csv-1",
            description: "",
            source: { kind: "manual_upload" },
            privacy: { redacted: true },
            revision: REV_ONE,
            file_count: 1,
            total_bytes: csvText.length,
            created_at: "2027-01-02T00:10:00Z",
            saved_at: "2027-01-02T00:10:00Z",
            updated_at: "2027-01-02T00:10:00Z",
            files: {
              "items/fixture.csv": { bytes: csvText.length, sha256: csvSha },
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      throw new Error(`unexpected request ${init?.method ?? "GET"} ${pathname}`);
    }),
  );

  const user = userEvent.setup();
  renderArtifacts();

  const uploadRegion = await screen.findByRole("region", { name: "Upload manual state items" });
  const csvFile = new File([csvText], "fixture.csv", { type: "text/csv" });
  fireEvent.drop(uploadRegion, {
    dataTransfer: {
      files: [csvFile],
      items: [{ kind: "file", getAsFile: () => csvFile }],
    },
  });

  expect(await within(uploadRegion).findByText("items/fixture.csv")).toBeVisible();
  expect(postCalls).toHaveLength(0);

  await user.type(within(uploadRegion).getByLabelText("Item ID"), "manual-csv-1");
  await user.click(within(uploadRegion).getByLabelText(/Reviewed locally for secrets/i));
  await user.click(within(uploadRegion).getByRole("button", { name: "Save items" }));

  await waitFor(() => expect(postCalls).toHaveLength(1));
  const call = postCalls[0]!;
  expect(call.contentType).toBe("application/gzip");
  const requestUrl = new URL(call.url, "http://localhost");
  expect(requestUrl.pathname).toBe("/api/ge/refinement/eval-artifacts/state-items/manual-csv-1/save");
  expect(requestUrl.searchParams.get("request_id")).toMatch(UUID_RE);

  const members = await readTarGz(call.body);
  expect(members.map((member) => member.path)).toEqual(["artifact.json", "items/fixture.csv"]);
  expect(members.every((member) => member.mode === "0000644")).toBe(true);
  const manifest = JSON.parse(new TextDecoder().decode(members[0]!.bytes)) as Record<string, unknown>;
  expect(manifest).toEqual({
    schema_version: 1,
    section: "state-items",
    id: "manual-csv-1",
    privacy: { redacted: true },
    files: {
      "items/fixture.csv": { bytes: csvText.length, sha256: csvSha },
    },
  });
  expect(new TextDecoder().decode(members[1]!.bytes)).toBe(csvText);

  const detail = await screen.findByRole("region", { name: "Artifact detail" });
  expect(
    within(detail).getByText(`se eval pull 'state-items' 'manual-csv-1' --revision '${REV_ONE}'`),
  ).toBeVisible();
  expect(within(detail).getByText("Browse & pull only")).toBeVisible();
  expect(within(detail).getByText("Redacted")).toBeVisible();
  expect(within(detail).getByText("Manual upload")).toBeVisible();
  expect(within(detail).queryByText(/runnable|sanitized/i)).not.toBeInTheDocument();
  expect(new URLSearchParams(window.location.search).get("artifact")).toBe("state-items/manual-csv-1");
});

it("supports keyboard file picking with mixed inputs and notes, previews files, and deletes the saved copy", async () => {
  const jsonText = '{"shop":"demo"}\n';
  const sqlText = "SELECT 1;\n";
  const notesText = "Manual state notes\n";
  const [jsonSha, sqlSha, notesSha] = await Promise.all([
    sha256Text(jsonText),
    sha256Text(sqlText),
    sha256Text(notesText),
  ]);
  let saved = false;
  let deleted = false;
  const postBodies: BodyInit[] = [];

  const dialogPrototype = HTMLDialogElement.prototype;
  const nativeShowModal = Object.getOwnPropertyDescriptor(dialogPrototype, "showModal");
  const nativeClose = Object.getOwnPropertyDescriptor(dialogPrototype, "close");
  Object.defineProperties(dialogPrototype, {
    showModal: { configurable: true, value: function showModal(this: HTMLDialogElement) { this.open = true; } },
    close: { configurable: true, value: function close(this: HTMLDialogElement) { this.open = false; } },
  });

  try {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://localhost");
        const pathname = url.pathname.replace(/^\/api\/ge/, "");
        if (init?.method === "POST" && pathname === "/refinement/eval-artifacts/state-items/mixed-1/save") {
          postBodies.push(init.body!);
          saved = true;
          return new Response(JSON.stringify({ section: "state-items", id: "mixed-1", revision: REV_ONE }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (init?.method === "POST" && pathname === "/refinement/eval-artifacts/state-items/mixed-1/delete") {
          deleted = true;
          return new Response(JSON.stringify({ section: "state-items", id: "mixed-1", revision: REV_ONE }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (pathname === "/refinement/eval-artifacts") {
          return new Response(
            JSON.stringify({
              format: 1,
              items: saved && !deleted
                ? [{
                    section: "state-items",
                    id: "mixed-1",
                    name: "mixed-1",
                    description: "",
                    source: { kind: "manual_upload" },
                    updated_at: "2027-01-02T00:10:00Z",
                    revision: REV_ONE,
                    file_count: 3,
                    total_bytes: jsonText.length + sqlText.length + notesText.length,
                    availability: "saved",
                    actions: ["preview", "archive"],
                  }]
                : [],
              counts: {
                "eval-plans": 0,
                edd: 0,
                "state-packs": 0,
                "eval-builds": 0,
                "state-items": saved && !deleted ? 1 : 0,
                total: saved && !deleted ? 1 : 0,
              },
              next: null,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (pathname === "/refinement/eval-artifacts/state-items/mixed-1") {
          return new Response(
            JSON.stringify({
              schema_version: 1,
              section: "state-items",
              id: "mixed-1",
              name: "mixed-1",
              description: "",
              source: { kind: "manual_upload" },
              privacy: { redacted: true },
              revision: REV_ONE,
              file_count: 3,
              total_bytes: jsonText.length + sqlText.length + notesText.length,
              created_at: "2027-01-02T00:10:00Z",
              saved_at: "2027-01-02T00:10:00Z",
              updated_at: "2027-01-02T00:10:00Z",
              files: {
                "items/data.json": { bytes: jsonText.length, sha256: jsonSha },
                "items/notes.txt": { bytes: notesText.length, sha256: notesSha },
                "items/seed.sql": { bytes: sqlText.length, sha256: sqlSha },
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (pathname === "/refinement/eval-artifacts/state-items/mixed-1/file") {
          return new Response(
            JSON.stringify({
              section: "state-items",
              id: "mixed-1",
              revision: REV_ONE,
              path: "items/seed.sql",
              size: sqlText.length,
              binary: false,
              truncated: false,
              withheld: false,
              text: sqlText,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        throw new Error(`unexpected request ${init?.method ?? "GET"} ${pathname}`);
      }),
    );

    const user = userEvent.setup();
    renderArtifacts("/tasks?section=eval-library&view=artifacts&artifactSection=state-items");

    const upload = await screen.findByRole("region", { name: "Upload manual state items" });
    const chooseButton = within(upload).getByRole("button", { name: /Choose fixture files/i });
    const fileInput = within(upload).getByLabelText("Fixture files input");
    const clickSpy = vi.spyOn(fileInput, "click");
    chooseButton.focus();
    await user.keyboard("{Enter}");
    expect(clickSpy).toHaveBeenCalledTimes(1);

    await user.upload(fileInput, [
      new File([jsonText], "data.json", { type: "application/json" }),
      new File([sqlText], "seed.sql", { type: "text/plain" }),
      new File(["remove me"], "extra.txt", { type: "text/plain" }),
    ]);

    expect(await within(upload).findByText("items/data.json")).toBeVisible();
    expect(within(upload).getByText("items/seed.sql")).toBeVisible();
    expect(within(upload).getByText("items/extra.txt")).toBeVisible();

    await user.click(within(upload).getByRole("button", { name: "Remove extra.txt" }));
    expect(within(upload).queryByText("items/extra.txt")).not.toBeInTheDocument();

    await user.type(within(upload).getByLabelText("Item ID"), "mixed-1");
    await user.type(within(upload).getByLabelText(/Notes/i), notesText);
    await user.click(within(upload).getByLabelText(/Reviewed locally for secrets/i));
    await user.click(within(upload).getByRole("button", { name: "Save items" }));

    await waitFor(() => expect(postBodies).toHaveLength(1));
    const members = await readTarGz(postBodies[0]);
    expect(members.map((member) => member.path)).toEqual([
      "artifact.json",
      "items/data.json",
      "items/notes.txt",
      "items/seed.sql",
    ]);

    const detail = await screen.findByRole("region", { name: "Artifact detail" });
    await user.click(within(detail).getByRole("button", { name: /items\/seed\.sql/ }));
    expect(await within(detail).findByText("SELECT 1;")).toBeVisible();

    await user.click(within(detail).getByRole("button", { name: "Delete" }));
    const dialog = within(screen.getByRole("dialog"));
    await user.click(dialog.getByRole("button", { name: "Delete" }));
    expect(await screen.findByText("Artifact deleted.")).toBeVisible();
    expect(deleted).toBe(true);
  } finally {
    if (nativeShowModal) Object.defineProperty(dialogPrototype, "showModal", nativeShowModal);
    else Reflect.deleteProperty(dialogPrototype, "showModal");
    if (nativeClose) Object.defineProperty(dialogPrototype, "close", nativeClose);
    else Reflect.deleteProperty(dialogPrototype, "close");
  }
});

it("refuses notes.txt collision, oversized files, .env files, and dropped directories locally", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/ge/refinement/eval-artifacts") {
        return new Response(
          JSON.stringify({
            format: 1,
            items: [],
            counts: { "eval-plans": 0, edd: 0, "state-packs": 0, "eval-builds": 0, "state-items": 0, total: 0 },
            next: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      throw new Error(`unexpected request ${url.pathname}`);
    }),
  );

  const user = userEvent.setup();
  renderArtifacts("/tasks?section=eval-library&view=artifacts&artifactSection=state-items");
  const upload = await screen.findByRole("region", { name: "Upload manual state items" });

  const envFile = new File(["SECRET=1\n"], ".env.local", { type: "text/plain" });
  const bigJson = new File([new Uint8Array(1024 * 1024 + 1)], "huge.json", { type: "application/json" });
  const notesFile = new File(["staged notes\n"], "Notes.txt", { type: "text/plain" });
  fireEvent.drop(upload, {
    dataTransfer: {
      items: [
        { kind: "file", webkitGetAsEntry: () => ({ isDirectory: true, name: "folder" }), getAsFile: () => null },
        { kind: "file", getAsFile: () => envFile },
        { kind: "file", getAsFile: () => bigJson },
        { kind: "file", getAsFile: () => notesFile },
      ],
      files: [envFile, bigJson, notesFile],
    },
  });

  expect(await within(upload).findByText("items/Notes.txt")).toBeVisible();
  const alert = await within(upload).findByRole("alert");
  expect(alert).toHaveTextContent(/directory/i);
  expect(alert).toHaveTextContent(/environment file/i);
  expect(alert).toHaveTextContent(/limit for \.json/i);

  await user.type(within(upload).getByLabelText("Item ID"), "notes-check-1");
  await user.type(within(upload).getByLabelText(/^Notes \(optional/i), "Conflicting note");
  await user.click(within(upload).getByLabelText(/Reviewed locally for secrets/i));

  expect(within(upload).getByText(/notes\.txt collision/i)).toBeVisible();
  expect(within(upload).getByRole("button", { name: "Save items" })).toBeDisabled();
});

it("retains exact request_id on transient retry, issues a new UUID after edit, and handles 409 conflict without overwrite", async () => {
  const requests: { id: string; requestId: string; size: number }[] = [];
  let mode: "503" | "409" | "200" = "503";

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const pathname = url.pathname.replace(/^\/api\/ge/, "");
      if (init?.method === "POST" && pathname.startsWith("/refinement/eval-artifacts/state-items/")) {
        const id = pathname.split("/")[4]!;
        const requestId = url.searchParams.get("request_id") ?? "";
        const size = init.body instanceof Blob ? init.body.size : 0;
        requests.push({ id, requestId, size });
        if (mode === "503") {
          return new Response(JSON.stringify({ detail: "Refinement is unavailable. Try again later." }), {
            status: 503,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (mode === "409") {
          return new Response(JSON.stringify({ detail: "Refinement could not do this. Reload the page and try again." }), {
            status: 409,
            headers: { "Content-Type": "application/json" },
          });
        }
        return new Response(JSON.stringify({ section: "state-items", id, revision: REV_ONE }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (pathname === "/refinement/eval-artifacts") {
        return new Response(
          JSON.stringify({
            format: 1,
            items: [],
            counts: { "eval-plans": 0, edd: 0, "state-packs": 0, "eval-builds": 0, "state-items": 0, total: 0 },
            next: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (pathname.startsWith("/refinement/eval-artifacts/state-items/")) {
        const id = pathname.split("/")[4]!;
        return new Response(
          JSON.stringify({
            schema_version: 1,
            section: "state-items",
            id,
            name: id,
            description: "",
            source: { kind: "manual_upload" },
            privacy: { redacted: true },
            revision: REV_ONE,
            file_count: 1,
            total_bytes: 5,
            created_at: "2027-01-02T00:10:00Z",
            saved_at: "2027-01-02T00:10:00Z",
            updated_at: "2027-01-02T00:10:00Z",
            files: { "items/a.csv": { bytes: 5, sha256: REV_ONE } },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      throw new Error(`unexpected request ${init?.method ?? "GET"} ${pathname}`);
    }),
  );

  const user = userEvent.setup();
  renderArtifacts("/tasks?section=eval-library&view=artifacts");
  const upload = await screen.findByRole("region", { name: "Upload manual state items" });

  await user.upload(
    within(upload).getByLabelText("Fixture files input"),
    new File(["a,b\n1,2\n"], "a.csv", { type: "text/csv" }),
  );
  await user.type(within(upload).getByLabelText("Item ID"), "retry-item");
  await user.click(within(upload).getByLabelText(/Reviewed locally for secrets/i));

  await user.click(within(upload).getByRole("button", { name: "Save items" }));
  expect(await within(upload).findByRole("alert")).toHaveTextContent(/unavailable/i);
  expect(requests).toHaveLength(1);

  // A rejected or duplicate drop leaves staged files unchanged and preserves the frozen retry attempt.
  const rejectedEnv = new File(["SECRET=1\n"], ".env", { type: "text/plain" });
  fireEvent.drop(upload, {
    dataTransfer: {
      items: [{ kind: "file", getAsFile: () => rejectedEnv }],
      files: [rejectedEnv],
    },
  });
  expect(await within(upload).findByText(/environment file/i)).toBeVisible();
  expect(within(upload).getByRole("button", { name: "Retry save" })).toBeVisible();

  // Retry preserves exact request_id and archive bytes.
  mode = "409";
  await user.click(within(upload).getByRole("button", { name: "Retry save" }));
  expect(await within(upload).findByText(/already exist with different contents/i)).toBeVisible();
  expect(requests).toHaveLength(2);
  expect(requests[1]!.requestId).toBe(requests[0]!.requestId);
  expect(requests[1]!.size).toBe(requests[0]!.size);
  expect(within(upload).getByRole("button", { name: "Open existing item" })).toBeVisible();

  // Changing the ID drops the frozen attempt and issues a fresh request_id.
  mode = "200";
  const idInput = within(upload).getByLabelText("Item ID");
  await user.clear(idInput);
  await user.type(idInput, "retry-item-v2");
  await user.click(within(upload).getByRole("button", { name: "Save items" }));

  await waitFor(() => expect(requests).toHaveLength(3));
  expect(requests[2]!.id).toBe("retry-item-v2");
  expect(requests[2]!.requestId).not.toBe(requests[0]!.requestId);
  expect(
    await screen.findByText(`se eval pull 'state-items' 'retry-item-v2' --revision '${REV_ONE}'`),
  ).toBeVisible();
});

it("resets staged files and aborts in-flight uploads when the signed-in owner changes", async () => {
  let aborted = false;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const pathname = url.pathname.replace(/^\/api\/ge/, "");
      if (init?.method === "POST" && pathname.startsWith("/refinement/eval-artifacts/state-items/")) {
        return new Promise<Response>((_, reject) => {
          init.signal?.addEventListener("abort", () => {
            aborted = true;
            reject(new DOMException("Aborted", "AbortError"));
          });
        });
      }
      if (pathname === "/refinement/eval-artifacts") {
        return new Response(
          JSON.stringify({
            format: 1,
            items: [],
            counts: { "eval-plans": 0, edd: 0, "state-packs": 0, "eval-builds": 0, "state-items": 0, total: 0 },
            next: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      throw new Error(`unexpected request ${init?.method ?? "GET"} ${pathname}`);
    }),
  );

  const user = userEvent.setup();
  window.history.replaceState({}, "", "/tasks?section=eval-library&view=artifacts");
  const { Wrapper } = liveWrapper();
  const rendered = render(<EvalLibrary userId={USER} />, { wrapper: Wrapper });

  const upload = await screen.findByRole("region", { name: "Upload manual state items" });
  await user.upload(
    within(upload).getByLabelText("Fixture files input"),
    new File(["k,v\n1,2\n"], "owner-a.csv", { type: "text/csv" }),
  );
  await user.type(within(upload).getByLabelText("Item ID"), "owner-a-item");
  await user.click(within(upload).getByLabelText(/Reviewed locally for secrets/i));
  await user.click(within(upload).getByRole("button", { name: "Save items" }));

  await waitFor(() => expect(within(upload).getByRole("button", { name: "Saving…" })).toBeDisabled());

  rendered.rerender(<EvalLibrary userId={identityStore.PRESETS.admin.userId} />);
  await waitFor(() => expect(aborted).toBe(true));
  const nextUpload = await screen.findByRole("region", { name: "Upload manual state items" });
  expect(within(nextUpload).getByLabelText("Item ID")).toHaveValue("");
  expect(within(nextUpload).queryByText("items/owner-a.csv")).not.toBeInTheDocument();
});

it("clears the local redaction confirmation whenever staged files or notes change", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/ge/refinement/eval-artifacts") {
        return new Response(
          JSON.stringify({
            format: 1,
            items: [],
            counts: { "eval-plans": 0, edd: 0, "state-packs": 0, "eval-builds": 0, "state-items": 0, total: 0 },
            next: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      throw new Error(`unexpected request ${url.pathname}`);
    }),
  );

  const user = userEvent.setup();
  renderArtifacts("/tasks?section=eval-library&view=artifacts&artifactSection=state-items");
  const upload = await screen.findByRole("region", { name: "Upload manual state items" });

  await user.upload(
    within(upload).getByLabelText("Fixture files input"),
    new File(["id\n1\n"], "first.csv", { type: "text/csv" }),
  );
  await user.type(within(upload).getByLabelText("Item ID"), "reconfirm-1");
  const checkbox = within(upload).getByLabelText(/Reviewed locally for secrets/i);
  const saveButton = within(upload).getByRole("button", { name: "Save items" });

  await user.click(checkbox);
  expect(checkbox).toBeChecked();
  expect(saveButton).toBeEnabled();

  await user.upload(
    within(upload).getByLabelText("Fixture files input"),
    new File(["id\n2\n"], "second.csv", { type: "text/csv" }),
  );
  expect(await within(upload).findByText("items/second.csv")).toBeVisible();
  expect(checkbox).not.toBeChecked();
  expect(saveButton).toBeDisabled();

  await user.click(checkbox);
  expect(checkbox).toBeChecked();
  await user.type(within(upload).getByLabelText(/^Notes \(optional/i), "added note");
  expect(checkbox).not.toBeChecked();
  expect(saveButton).toBeDisabled();

  await user.click(checkbox);
  expect(checkbox).toBeChecked();
  await user.click(within(upload).getByRole("button", { name: "Remove second.csv" }));
  expect(checkbox).not.toBeChecked();
  expect(saveButton).toBeDisabled();
});
