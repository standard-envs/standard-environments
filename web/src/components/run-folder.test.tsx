import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { RunFolder, formatBytes, leafName, readable } from "./run-folder";

const TRIAL = "f4aae43e-ab90-4349-8f20-93b70ca3d2c1";
const TRIAL_DIR = "sha256-cfd0053a3156f1ca3f7a7ed34__76xRtLW";
// The wire shape `GET /trials/{id}/files?directory=` returns (TrialFileListing, 452).
const ROOT = {
  files: [
    {
      path: "result.json",
      media_type: "application/json",
      size_bytes: 900,
      modified_at: null,
      previewable: true,
      downloadable: true,
    },
  ],
  truncated: false,
  directories: [TRIAL_DIR],
};
const VERIFIER = `${TRIAL_DIR}/verifier`;
const CHILD = {
  files: [
    {
      path: `${TRIAL_DIR}/artifacts.tar.gz`,
      media_type: "application/gzip",
      size_bytes: 62_000_000,
      modified_at: null,
      previewable: false,
      downloadable: false,
    },
  ],
  truncated: false,
  directories: [VERIFIER],
};
const GRADE = {
  path: `${VERIFIER}/grade_details.json`,
  media_type: "application/json",
  size_bytes: 1615,
  modified_at: null,
  previewable: true,
  downloadable: true,
};

afterEach(() => vi.unstubAllGlobals());

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

/** The server's own shape: one listing per directory, children on request. */
async function folder(url: string): Promise<Response> {
  const parsed = new URL(url, "http://test");
  if (parsed.pathname.endsWith("/files")) {
    const directory = parsed.searchParams.get("directory");
    if (directory === "") return json(ROOT);
    if (directory === TRIAL_DIR) return json(CHILD);
    return json({ files: [GRADE], truncated: false, directories: [] });
  }
  return json({ ...GRADE, truncated: false, text: '{"grading_run_status":"completed"}' });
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

it("names the leaf of a path and formats sizes", () => {
  expect(leafName(`${VERIFIER}/grade_details.json`)).toBe("grade_details.json");
  expect(leafName("result.json")).toBe("result.json");
  expect(formatBytes(1615)).toBe("1.6 KB");
});

it("indents whole JSON and leaves a truncated tail as written", () => {
  expect(readable('{"a":1}', "application/json", false)).toBe('{\n  "a": 1\n}');
  expect(readable('"a":1}', "application/json", true)).toBe('"a":1}');
  expect(readable("{not json", "application/json", false)).toBe("{not json");
});

it("indents JSON without changing a number it cannot hold", () => {
  // A nanosecond timestamp is past 2^53: parsing it as a number shows another value.
  const text = '{"at":1759865432123456789,"n":9007199254740993,"f":1.0,"e":[],"o":{},"s":"a\\u00e9 {,:}"}';
  expect(readable(text, "application/json", false)).toBe(
    [
      "{",
      '  "at": 1759865432123456789,',
      '  "n": 9007199254740993,',
      '  "f": 1.0,',
      '  "e": [],',
      '  "o": {},',
      '  "s": "aé {,:}"',
      "}",
    ].join("\n"),
  );
  expect(readable("[1, [2, 3]]", "application/json", false)).toBe(
    "[\n  1,\n  [\n    2,\n    3\n  ]\n]",
  );
});

it("leaves JSON as written when indenting it would blow up", () => {
  // Indentation grows with depth at every delimiter: 1,000 levels is millions of spaces.
  const deep = `${"[".repeat(1_000)}1${"]".repeat(1_000)}`;
  expect(readable(deep, "application/json", false)).toBe(deep);
  // Within the depth limit, many short items on deep lines still outgrow the size limit.
  const wide = `${"[".repeat(64)}${Array(100_000).fill("1").join(",")}${"]".repeat(64)}`;
  expect(readable(wide, "application/json", false)).toBe(wide);
  // Text past the input limit is never tokenised, however small its indented form.
  const flat = `[${Array(600_000).fill("0").join(",")}]`;
  expect(readable(flat, "application/json", false)).toBe(flat);
  const fine = `${"[".repeat(64)}1${"]".repeat(64)}`;
  expect(readable(fine, "application/json", false)).not.toBe(fine);
});

it("fetches one directory at a time, only when it is expanded", async () => {
  const user = userEvent.setup();
  const fetchSpy = renderFolder(folder);

  expect(await screen.findByText("result.json")).toBeInTheDocument();
  // The root listing alone: nothing below the trial directory has been read.
  expect(fetchSpy).toHaveBeenCalledTimes(1);
  expect(screen.queryByText("artifacts.tar.gz")).toBeNull();

  await user.click(screen.getByRole("button", { name: `${TRIAL_DIR}/` }));

  expect(await screen.findByText("artifacts.tar.gz")).toBeInTheDocument();
  expect(fetchSpy).toHaveBeenCalledTimes(2);
  // A file the site cannot check is still listed, and says it is not served.
  expect(screen.getByText("not served")).toHaveAttribute("title", "The site cannot check this file, so it is not served.");

  await user.click(screen.getByRole("button", { name: "verifier/" }));

  expect(await screen.findByRole("button", { name: "grade_details.json" })).toBeVisible();
  expect(fetchSpy).toHaveBeenCalledTimes(3);
});

it("previews a text file on click", async () => {
  const user = userEvent.setup();
  renderFolder(folder);

  await user.click(await screen.findByRole("button", { name: "result.json" }));

  expect(await screen.findByText(/"grading_run_status": "completed"/)).toBeInTheDocument();
});

it("says so when the run left nothing", async () => {
  renderFolder(async () => json({ files: [], truncated: false, directories: [] }));

  expect(await screen.findByText("This run left no retained files.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "download folder" })).toBeNull();
});

it("reads nothing until the folder is opened", async () => {
  const user = userEvent.setup();
  const fetchSpy = renderFolder(folder, false);

  expect(fetchSpy).not.toHaveBeenCalled();
  // The whole package is one click away before the folder is opened.
  expect(screen.getByRole("button", { name: "download folder" })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "show run folder" }));

  expect(await screen.findByText("result.json")).toBeInTheDocument();
  expect(fetchSpy).toHaveBeenCalledTimes(1);
});

it("says when the server cut the listing short", async () => {
  renderFolder(async () => json({ ...ROOT, truncated: true }));

  expect(await screen.findByText(/holds more files than are listed/)).toBeInTheDocument();
});

it("names a listing failure", async () => {
  renderFolder(async () => new Response("boom", { status: 503 }));

  expect(await screen.findByRole("alert")).toHaveTextContent("HTTP 503");
});

it("says a directory is loading with a real ellipsis, never an escape code", async () => {
  // A listing that never answers keeps the pending text on screen.
  renderFolder(() => new Promise<Response>(() => {}));

  expect(await screen.findByText("loading run folder…")).toBeInTheDocument();
  expect(screen.queryByText(/\\u2026/)).toBeNull();
});

it("says so inside a directory whose own listing was cut", async () => {
  const user = userEvent.setup();
  renderFolder(async (url) => {
    const directory = new URL(url, "http://test").searchParams.get("directory");
    return directory === TRIAL_DIR ? json({ ...CHILD, truncated: true }) : folder(url);
  });

  await user.click(await screen.findByRole("button", { name: `${TRIAL_DIR}/` }));

  expect(await screen.findByText("artifacts.tar.gz")).toBeInTheDocument();
  expect(screen.getByText("Not every file in this directory is listed.")).toBeInTheDocument();
});

it("never calls a cut root listing an empty folder", async () => {
  // The server's shape when every root name was skipped or the folder could not be read.
  renderFolder(async () => json({ files: [], truncated: true, directories: [] }));

  expect(
    await screen.findByText(/holds more files than are listed/),
  ).toBeInTheDocument();
  expect(screen.queryByText("This run left no retained files.")).toBeNull();
  // A cut listing is no proof the folder is empty, so the archive stays on offer.
  expect(screen.getByRole("button", { name: "download folder" })).toBeInTheDocument();
});

it("reads the agent phase folder through the phase=agent routes (#2281)", async () => {
  const user = userEvent.setup();
  const fetchSpy = vi.fn(folder);
  vi.stubGlobal("fetch", fetchSpy);
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <RunFolder trialId={TRIAL} devUserId="dev-admin" phase="agent" />
    </QueryClientProvider>,
  );

  expect(screen.getByRole("heading", { name: "agent phase folder" })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "show agent phase folder" }));
  await user.click(await screen.findByRole("button", { name: "result.json" }));
  expect(await screen.findByText(/"grading_run_status": "completed"/)).toBeInTheDocument();

  const urls = fetchSpy.mock.calls.map(([url]) => new URL(String(url), "http://test"));
  expect(urls.map((url) => [url.pathname.split("/").at(-1), url.searchParams.get("phase")])).toEqual([
    ["files", "agent"],
    ["content", "agent"],
  ]);
});

it("keeps the run folder and the agent folder apart on one page and one client (#2281)", async () => {
  const fetchSpy = vi.fn(async (url: string) => {
    const agent = new URL(url, "http://test").searchParams.get("phase") === "agent";
    const path = agent ? "image-build-environment.jsonl" : "result.json";
    return json({ files: [{ ...ROOT.files[0], path }], truncated: false, directories: [] });
  });
  vi.stubGlobal("fetch", fetchSpy);
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <RunFolder trialId={TRIAL} devUserId="dev-admin" defaultShown />
      <RunFolder trialId={TRIAL} devUserId="dev-admin" defaultShown phase="agent" />
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("button", { name: "image-build-environment.jsonl" })).toBeInTheDocument();
  expect(await screen.findByRole("button", { name: "result.json" })).toBeInTheDocument();
  expect(fetchSpy).toHaveBeenCalledTimes(2);
});

/** Render an agent phase folder whose listing route answers 404 and assert the missing-tree alert. */
async function assertMissingAgentPhaseTreeAlert() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify({ detail: `no trial ${TRIAL}` }), { status: 404 })),
  );
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <RunFolder trialId={TRIAL} devUserId="dev-admin" defaultShown phase="agent" />
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("alert")).toHaveTextContent(
    "This trial's agent phase folder is unavailable in storage.",
  );
  expect(screen.queryByText("This run left no retained files.")).toBeNull();
  expect(screen.queryByRole("button", { name: "download folder" })).toBeNull();
}

it(
  "reports a missing agent phase tree as unavailable instead of empty",
  assertMissingAgentPhaseTreeAlert,
);

it("shows the HTTP 402 remedy when downloading the run folder is refused", async () => {
  const remedy =
    "The organization paying for this download has no prepaid credit left. Ask an owner to add credit in Settings → Usage, then retry.";
  const user = userEvent.setup();
  renderFolder(
    async () =>
      new Response(JSON.stringify({ detail: remedy }), {
        status: 402,
        headers: { "content-type": "application/json" },
      }),
    false,
  );

  await user.click(screen.getByRole("button", { name: "download folder" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(remedy);
});

it("keeps Download failed on non-402 run folder download failures", async () => {
  const user = userEvent.setup();
  renderFolder(async () => new Response("boom", { status: 503 }), false);

  await user.click(screen.getByRole("button", { name: "download folder" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Download failed");
});
