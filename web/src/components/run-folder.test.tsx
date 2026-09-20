import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { RunFolder, formatBytes, groupByDirectory, readable } from "./run-folder";

const TRIAL = "f4aae43e-ab90-4349-8f20-93b70ca3d2c1";
const TRIAL_DIR = "sha256-cfd0053a3156f1ca3f7a7ed34__76xRtLW";
// The wire shape `GET /trials/{id}/files` returns (TrialFileRead, 451).
const FILES = [
  { path: "result.json", media_type: "application/json", size_bytes: 900, previewable: true },
  {
    path: `${TRIAL_DIR}/verifier/grade_details.json`,
    media_type: "application/json",
    size_bytes: 1615,
    previewable: true,
  },
  {
    path: `${TRIAL_DIR}/artifacts/tmp/apex_final.tar.gz`,
    media_type: "application/gzip",
    size_bytes: 62_000_000,
    previewable: false,
  },
].map((file) => ({
  ...file,
  modified_at: "2026-09-20T16:07:13Z",
  downloadable: file.size_bytes <= 32 * 1024 * 1024,
}));

afterEach(() => vi.unstubAllGlobals());

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

function renderFolder(
  fetchMock: (url: string) => Promise<Response>,
  defaultShown = true,
) {
  const fetchSpy = vi.fn(fetchMock);
  vi.stubGlobal("fetch", fetchSpy);
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <RunFolder trialId={TRIAL} devUserId="dev-admin" defaultShown={defaultShown} />
    </QueryClientProvider>,
  );
  return fetchSpy;
}

it("groups files under their directory, the job's own files first", () => {
  const groups = groupByDirectory(
    FILES.map((file) => ({
      path: file.path,
      mediaType: file.media_type,
      sizeBytes: file.size_bytes,
      modifiedAt: file.modified_at,
      previewable: file.previewable,
      downloadable: file.downloadable,
    })),
  );
  expect(groups.map((group) => group.directory)).toEqual([
    "",
    `${TRIAL_DIR}/artifacts/tmp`,
    `${TRIAL_DIR}/verifier`,
  ]);
});

it("indents whole JSON and leaves a truncated tail as written", () => {
  expect(readable('{"a":1}', "application/json", false)).toBe('{\n  "a": 1\n}');
  expect(readable('"a":1}', "application/json", true)).toBe('"a":1}');
  expect(readable("{not json", "application/json", false)).toBe("{not json");
  expect(formatBytes(1615)).toBe("1.6 KB");
});

it("lists every file, previews text on click, and offers binaries as download only", async () => {
  const user = userEvent.setup();
  renderFolder(async (url) => {
    const parsed = new URL(url, "http://test");
    if (parsed.pathname.endsWith("/files")) return json({ files: FILES, truncated: false });
    expect(parsed.pathname.endsWith("/files/content")).toBe(true);
    expect(parsed.searchParams.get("path")).toBe(
      `${TRIAL_DIR}/verifier/grade_details.json`,
    );
    return json({ ...FILES[1], truncated: false, text: '{"grading_run_status":"completed"}' });
  });

  expect(await screen.findByText("3 files")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "download folder" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "apex_final.tar.gz" })).toBeNull();
  expect(screen.getByText("apex_final.tar.gz")).toBeInTheDocument();
  // Two files can be downloaded; the 62 MB binary says why it cannot.
  expect(screen.getAllByRole("button", { name: "download" })).toHaveLength(2);
  expect(screen.getByText("too large")).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "grade_details.json" }));

  expect(await screen.findByText(/"grading_run_status": "completed"/)).toBeInTheDocument();
});

it("says so when the run left nothing", async () => {
  renderFolder(async () => json({ files: [], truncated: false }));

  expect(await screen.findByText("This run left no retained files.")).toBeInTheDocument();
});

it("reads nothing until the folder is opened", async () => {
  const user = userEvent.setup();
  const fetchSpy = renderFolder(async () => json({ files: FILES, truncated: false }), false);

  expect(fetchSpy).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "show run folder" }));

  expect(await screen.findByText("3 files")).toBeInTheDocument();
  expect(fetchSpy).toHaveBeenCalledTimes(1);
});

it("says when the server cut the listing short", async () => {
  renderFolder(async () => json({ files: FILES, truncated: true }));

  expect(await screen.findByText(/holds more files than are listed/)).toBeInTheDocument();
});

it("names a listing failure", async () => {
  renderFolder(async () => new Response("boom", { status: 503 }));

  expect(await screen.findByRole("alert")).toHaveTextContent("HTTP 503");
});
