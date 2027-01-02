import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import * as textDiff from "@/lib/text-diff";

import { AT, evalRecord, taskRecord } from "../../evals/eval-records.test-support";
import { selectCommittedTarget } from "./eval-library-compare";
import { EvalLibraryTaskPageView } from "./eval-library-task-page";

const TASK_UUID = "cd14d2fa-f954-5a59-9c54-2d8aba279e27";
const EVAL_ID = "eval-library-1";
const REV_1 = "1111111111111111111111111111111111111111";
const REV_2 = "2222222222222222222222222222222222222222";

type Answer = { status?: number; body: unknown };

/** Build one format-1 library task detail payload with configurable publications and files. */
function libraryDetail(
  publications: Record<string, unknown>[] = [
    {
      repository: "example-org/notes",
      repository_id: 47,
      branch: "eval/close-duplicates",
      commit: "abc1234567890",
      path: "evals/close_duplicates",
      pull_request: "https://github.com/example-org/notes/pull/42",
      action: "accept",
      at: "2026-12-24T10:00:00Z",
      unconfirmed: false,
    },
  ],
  files: Record<string, unknown>[] = [
    { path: "instruction.md", size: 30, binary: false, truncated: false },
    { path: "tests/test_outputs.py", size: 40, binary: false, truncated: false },
    { path: "removed.txt", size: 14, binary: false, truncated: false },
    { path: "large.txt", size: 300_000, binary: false, truncated: true },
    { path: "data.bin", size: 128, binary: true, truncated: false },
    { path: "withheld.txt", size: 64, binary: false, truncated: false, withheld: true },
  ],
) {
  return {
    format: 1,
    library_tasks: [
      {
        id: TASK_UUID,
        eval: EVAL_ID,
        name: "close_duplicates",
        org: "acme",
        type: "single",
        status: "gated",
        reason: null,
        setup: null,
        created_at: AT,
        updated_at: "2026-12-24T10:00:00Z",
        project: {
          key: "repo:example-org/notes",
          label: "example-org/notes",
          repository: "example-org/notes",
          workflow: null,
          workflow_name: null,
          lane: null,
          skill: "notes",
          folder: "skills/notes",
        },
        round: null,
        refinements: [],
        retry_of: null,
        from_map: null,
        previous: null,
        variation_of: null,
        has_map: false,
        map_eval: null,
        published: publications.some((pub) => !pub.unconfirmed),
        publications,
        files: {
          status: "available",
          count: files.length,
          binary_count: files.filter((file) => file.binary).length,
          truncated_count: files.filter((file) => file.truncated).length,
          archive: "available",
        },
      },
    ],
    evals: [evalRecord({ id: EVAL_ID, status: "passed", type: "single", actions: [] })],
    tasks: [taskRecord({ id: TASK_UUID, eval: EVAL_ID, name: "close_duplicates", status: "gated" })],
    gates: [],
    library_files: files,
  };
}

/** Build one EvalTreeRead payload at *revision*. */
function committedTree(
  revision = REV_1,
  files: { path: string; size: number }[] = [
    { path: "README.md", size: 18 },
    { path: "task/task.toml", size: 22 },
    { path: "task/instruction.md", size: 35 },
    { path: "task/tests/test_outputs.py", size: 40 },
    { path: "task/large.txt", size: 300_000 },
    { path: "task/data.bin", size: 128 },
    { path: "task/withheld.txt", size: 64 },
  ],
) {
  return {
    source_id: "00000000-0000-4000-8000-000000000099",
    full_name: "example-org/notes",
    path: "evals/close_duplicates",
    revision,
    files,
  };
}

/** Stub refinement and committed repo-source eval-tree routes. */
function app(options: {
  detail?: Answer;
  tree?: Answer;
  origFiles?: Record<string, Answer>;
  gitFiles?: Record<string, Answer>;
} = {}) {
  const state = {
    detail: options.detail ?? { body: libraryDetail() },
    tree: options.tree ?? { body: committedTree() },
    origFiles: {
      "instruction.md": { body: { binary: false, truncated: false, text: "# Close duplicates\nOld line" } },
      "tests/test_outputs.py": { body: { binary: false, truncated: false, text: "assert True\n" } },
      "removed.txt": { body: { binary: false, truncated: false, text: "only original" } },
      "large.txt": { body: { binary: false, truncated: true, text: "cut orig" } },
      ...(options.origFiles ?? {}),
    } as Record<string, Answer>,
    gitFiles: {
      [`${REV_1}:README.md`]: { body: { path: "README.md", size: 18, binary: false, truncated: false, text: "# Committed README" } },
      [`${REV_1}:task/task.toml`]: { body: { path: "task/task.toml", size: 22, binary: false, truncated: false, text: "[task]\nname = 'x'" } },
      [`${REV_1}:task/instruction.md`]: {
        body: { path: "task/instruction.md", size: 35, binary: false, truncated: false, text: "# Close duplicates\nNew line" },
      },
      [`${REV_1}:task/tests/test_outputs.py`]: {
        body: { path: "task/tests/test_outputs.py", size: 40, binary: false, truncated: false, text: "assert True\n" },
      },
      [`${REV_1}:task/large.txt`]: {
        body: { path: "task/large.txt", size: 300_000, binary: false, truncated: true, text: "cut git" },
      },
      [`${REV_1}:task/data.bin`]: {
        body: { path: "task/data.bin", size: 128, binary: true, truncated: false, text: null },
      },
      [`${REV_1}:task/withheld.txt`]: {
        body: { path: "task/withheld.txt", size: 64, binary: false, truncated: false, text: "clean committed text" },
      },
      ...(options.gitFiles ?? {}),
    } as Record<string, Answer>,
    treeRequests: [] as string[],
    gitFileRequests: [] as string[],
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://localhost");
    const path = url.pathname.replace(/^\/api\/ge/, "");
    let answer: Answer;
    if (path === "/refinement/status") {
      answer = { body: { configured: true } };
    } else if (path === `/refinement/eval-library/${TASK_UUID}`) {
      answer = state.detail;
    } else if (path === `/refinement/evals/${EVAL_ID}/tasks/${TASK_UUID}/files`) {
      const requested = url.searchParams.get("path") ?? "";
      answer = state.origFiles[requested] ?? { status: 404, body: { detail: "Not found" } };
    } else if (path === "/repo-sources/eval-tree") {
      state.treeRequests.push(url.search);
      answer = state.tree;
    } else if (path === "/repo-sources/eval-tree/file") {
      const rev = url.searchParams.get("revision") ?? "";
      const file = url.searchParams.get("file") ?? "";
      state.gitFileRequests.push(`${rev}:${file}`);
      answer = state.gitFiles[`${rev}:${file}`] ?? { status: 404, body: { detail: "Not found" } };
    } else {
      throw new Error(`unexpected fetch ${path}${url.search}`);
    }
    return new Response(JSON.stringify(answer.body), { status: answer.status ?? 200 });
  }));
  return state;
}

/** Mount the library task detail page inside the live-events test wrapper with 0ms retry backoff. */
function renderTask() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, retryDelay: 0, gcTime: Infinity } },
  });
  const { Wrapper } = liveWrapper(client);
  return render(<EvalLibraryTaskPageView taskId={TASK_UUID} />, { wrapper: Wrapper });
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("collapses unchanged context around a small edit in a long file", async () => {
  const lines = Array.from({ length: 2801 }, (_, index) => `line ${index}`);
  const changed = [...lines];
  changed[1400] = "replacement";
  app({
    origFiles: { "instruction.md": { body: { binary: false, truncated: false, text: lines.join("\n") } } },
    gitFiles: {
      [`${REV_1}:task/instruction.md`]: {
        body: { path: "task/instruction.md", size: 30000, binary: false, truncated: false, text: changed.join("\n") },
      },
    },
  });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  await userEvent.click(within(files).getByRole("button", { name: "Compare" }));
  for (const source of within(within(files).getByRole("group", { name: "File source" })).getAllByRole("button")) {
    expect(source).toHaveClass("font-bold");
  }
  const pane = within(files).getByRole("region", { name: "Compare task/instruction.md" });
  const diff = await within(pane).findByLabelText("Unified line diff");
  expect(within(diff).getAllByText("… 1397 unchanged lines …")).toHaveLength(2);
  expect(within(diff).getByText("- line 1400")).toBeInTheDocument();
  expect(within(diff).getByText("+ replacement")).toBeInTheDocument();
  expect(Array.from(diff.querySelectorAll("[data-diff-row]"), (row) => row.textContent).slice(-4)).toEqual([
    "  line 1401", "  line 1402", "  line 1403", "… 1397 unchanged lines …",
  ]);
  expect(diff.querySelectorAll("[data-diff-row]").length).toBeLessThanOrEqual(20);
});

it("shows both changed hunks and collapses the unchanged lines between them", async () => {
  const middle = Array.from({ length: 10 }, (_, index) => `common ${index}`);
  const original = ["start", "old first", ...middle, "old second", "end"].join("\n");
  const current = ["start", "new first", ...middle, "new second", "end"].join("\n");
  app({
    origFiles: { "instruction.md": { body: { binary: false, truncated: false, text: original } } },
    gitFiles: {
      [`${REV_1}:task/instruction.md`]: {
        body: { path: "task/instruction.md", size: current.length, binary: false, truncated: false, text: current },
      },
    },
  });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  await userEvent.click(within(files).getByRole("button", { name: "Compare" }));
  const diff = await within(files).findByLabelText("Unified line diff");
  for (const line of ["- old first", "+ new first", "- old second", "+ new second", "common 0", "common 7", "common 8", "common 9"]) {
    expect(within(diff).getByText(line)).toBeInTheDocument();
  }
  expect(within(diff).getByText("… 4 unchanged lines …")).toBeInTheDocument();
  expect(within(diff).queryByText("common 4")).toBeNull();
  expect(within(diff).queryByText("common 6")).toBeNull();
});

/** Open the inline comparison of two versions of instruction.md. */
async function compareText(original: string, current: string) {
  app({
    origFiles: { "instruction.md": { body: { binary: false, truncated: false, text: original } } },
    gitFiles: {
      [`${REV_1}:task/instruction.md`]: {
        body: { path: "task/instruction.md", size: current.length, binary: false, truncated: false, text: current },
      },
    },
  });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  await userEvent.click(within(files).getByRole("button", { name: "Compare" }));
  return within(files).findByLabelText("Unified line diff");
}

const noNewline = "\\ No newline at end of file";

it.each([
  ["", "new", ["+ new", noNewline]],
  ["", "\n", ["+ "]],
  ["\n", "", ["- "]],
  ["same", "same\n", ["- same", noNewline, "+ same"]],
  ["same\n", "same", ["- same", "+ same", noNewline]],
  ["same\n", "same\n\n", ["  same", "+ "]],
  ["same\nnext", "same\r\nnext", ["- same", "+ same␍", "  next"]],
] as const)("distinguishes blank lines from final newline changes (%j to %j)", async (original, current, lines) => {
  const diff = await compareText(original, current);
  expect(Array.from(diff.querySelectorAll("pre > div"), (row) => row.textContent)).toEqual(lines);
});

it.each([
  ["trailing spaces", "two words", "two words  ", ["- two words", "+ two words··"]],
  ["a tab", "foo\t", "foo", ["- foo→", "+ foo"]],
  ["a carriage return", "foo\rbar", "foobar", ["- foo␍bar", "+ foobar"]],
  ["mixed whitespace", "a\tb \r\nold \t \r", "a\tb \r\n\tnew  \r", ["  a→b·␍", "- old·→·␍", "+ →new··␍"]],
] as const)("makes %s visible in the diff", async (_, original, current, lines) => {
  const diff = await compareText(original, current);
  expect(Array.from(diff.querySelectorAll("[data-diff-row]"), (row) => row.textContent)).toEqual(lines);
});

it("highlights generated whitespace markers and leaves literal symbols unmarked", async () => {
  const diff = await compareText("ctx\t \r\n→·␍", "ctx\t \r\n\t \r");
  const [context, removed, added] = diff.querySelectorAll("[data-diff-row]");
  expect(context.querySelector("mark")?.textContent).toBe("→·␍");
  expect(removed.textContent).toBe("- →·␍");
  expect(removed.querySelector("mark")).toBeNull();
  expect(added.querySelector("mark")?.textContent).toBe("→·␍");
});

it("switches between Original, Current (Git), and Compare views with Tests filter, exact equality, and non-text guards", async () => {
  const state = app();
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Close duplicates\nOld line"));
  expect(state.treeRequests).toEqual([]);

  await userEvent.click(within(files).getByRole("button", { name: "Current (Git)" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Close duplicates\nNew line"));
  expect(state.treeRequests).toEqual(["?path=evals%2Fclose_duplicates&repository_id=47"]);
  expect(within(files).getByText(/example-org\/notes · evals\/close_duplicates @ 11111111/)).toBeInTheDocument();

  await userEvent.click(within(files).getByRole("button", { name: "Tests (1)" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("assert True\n"));

  await userEvent.click(within(files).getByRole("button", { name: "Compare" }));
  expect(await within(files).findByText("Modified")).toBeInTheDocument();
  expect(within(files).getByText("- Old line")).toBeInTheDocument();
  expect(within(files).getByText("+ New line")).toBeInTheDocument();
  expect(within(files).getAllByText("Added in Git")).toHaveLength(2);
  expect(within(files).getByText("Only in original")).toBeInTheDocument();

  const gitFetchesBeforeSingleSide = state.gitFileRequests.length;
  await userEvent.click(within(files).getByRole("button", { name: /README\.md/ }));
  expect(await within(files).findByText("Added in Git. Switch to Current (Git) to view the file.")).toBeInTheDocument();
  expect(state.gitFileRequests).toHaveLength(gitFetchesBeforeSingleSide);

  await userEvent.click(within(files).getByRole("button", { name: /task\/removed\.txt/ }));
  expect(await within(files).findByText("Only in original. Switch to Original to view the file.")).toBeInTheDocument();
  expect(state.gitFileRequests).toHaveLength(gitFetchesBeforeSingleSide);

  await userEvent.click(within(files).getByRole("button", { name: /task\/tests\/test_outputs\.py/ }));
  expect(await within(files).findByText("Matches")).toBeInTheDocument();
  expect(within(files).getByText("Displayed text matches (no visible differences).")).toBeInTheDocument();

  await userEvent.click(within(files).getByRole("button", { name: /task\/large\.txt/ }));
  expect(await within(files).findByText("Truncated at 256 KB — text comparison unavailable.")).toBeInTheDocument();

  await userEvent.click(within(files).getByRole("button", { name: /task\/data\.bin/ }));
  expect(await within(files).findByText("Binary file — text comparison unavailable.")).toBeInTheDocument();

  await userEvent.click(within(files).getByRole("button", { name: /task\/withheld\.txt/ }));
  const withheldPane = within(files).getByRole("region", { name: "Compare task/withheld.txt" });
  expect(await within(withheldPane).findByText("Withheld file text — text comparison unavailable.")).toBeInTheDocument();
  expect(within(withheldPane).queryByText("Matches")).toBeNull();
  expect(within(withheldPane).queryByText("Modified")).toBeNull();
});

it("handles 409 revision drift with Reload current files without mixing revisions", async () => {
  const state = app({
    gitFiles: {
      [`${REV_1}:task/instruction.md`]: { status: 409, body: { detail: `main has moved to ${REV_2}` } },
      [`${REV_2}:task/instruction.md`]: {
        body: { path: "task/instruction.md", size: 20, binary: false, truncated: false, text: "# Updated on REV_2" },
      },
    },
  });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  await userEvent.click(within(files).getByRole("button", { name: "Current (Git)" }));
  expect(await within(files).findByText(`main has moved to ${REV_2}`)).toBeInTheDocument();

  state.tree = { body: committedTree(REV_2) };
  await userEvent.click(within(files).getByRole("button", { name: "Reload current files" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Updated on REV_2"));
  expect(within(files).getByText(/example-org\/notes · evals\/close_duplicates @ 22222222/)).toBeInTheDocument();
});

it("handles 404 unmerged and 502 GitHub failures cleanly without breaking Original files", async () => {
  const state = app({
    tree: { status: 404, body: { detail: "no eval at evals/close_duplicates on main" } },
  });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Close duplicates\nOld line"));

  await userEvent.click(within(files).getByRole("button", { name: "Current (Git)" }));
  expect(await within(files).findByText("no eval at evals/close_duplicates on main")).toBeInTheDocument();

  await userEvent.click(within(files).getByRole("button", { name: "Original" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Close duplicates\nOld line"));

  state.tree = { status: 502, body: { detail: "GitHub unavailable" } };
  await userEvent.click(within(files).getByRole("button", { name: "Current (Git)" }));
  await userEvent.click(await within(files).findByRole("button", { name: "Retry" }));
  expect(await within(files).findByText("GitHub unavailable")).toBeInTheDocument();
});

it("hides Current (Git) and Compare for unpublished tasks and resets state on viewer switch", async () => {
  const state = app({ detail: { body: libraryDetail([]) } });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  expect(within(files).queryByRole("button", { name: "Current (Git)" })).toBeNull();
  expect(within(files).queryByRole("button", { name: "Compare" })).toBeNull();
  expect(state.treeRequests).toEqual([]);

  cleanup();
  const published = app();
  renderTask();
  const section = await screen.findByRole("region", { name: "Task files" });
  await userEvent.click(within(section).getByRole("button", { name: "Current (Git)" }));
  await waitFor(() => expect(section.querySelector("pre code")?.textContent).toBe("# Close duplicates\nNew line"));

  published.detail = { status: 404, body: { detail: "Eval not found" } };
  act(() => identityStore.setIdentity(identityStore.PRESETS.lab));
  expect(await screen.findByText("Task not found.")).toBeInTheDocument();
  expect(screen.queryByText(/example-org\/notes · evals\/close_duplicates/)).toBeNull();
});

it("falls back to legacy repository name when publication receipt lacks repository_id", async () => {
  const state = app({
    detail: {
      body: libraryDetail([
        {
          repository: "example-org/notes",
          repository_id: null,
          branch: "eval/close-duplicates",
          commit: "abc1234567890",
          path: "evals/close_duplicates",
          pull_request: "https://github.com/example-org/notes/pull/42",
          action: "accept",
          at: "2026-12-24T10:00:00Z",
          unconfirmed: false,
        },
      ]),
    },
  });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  await userEvent.click(within(files).getByRole("button", { name: "Current (Git)" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Close duplicates\nNew line"));
  expect(state.treeRequests).toEqual(["?path=evals%2Fclose_duplicates&repository=example-org%2Fnotes"]);
});

it("refuses Compare when original files are lost and prefers confirmed accept receipts over newer setup receipts", async () => {
  const detail = libraryDetail(
    [
      {
        repository: "example-org/notes",
        repository_id: 99,
        branch: "eval/setup-draft",
        commit: "9999999999",
        path: "evals/setup_draft",
        pull_request: "https://github.com/example-org/notes/pull/99",
        action: "setup",
        at: "2026-12-25T10:00:00Z",
        unconfirmed: false,
      },
      {
        repository: "example-org/notes",
        repository_id: 47,
        branch: "eval/close-duplicates",
        commit: "abc1234567890",
        path: "evals/close_duplicates",
        pull_request: "https://github.com/example-org/notes/pull/42",
        action: "accept",
        at: "2026-12-24T10:00:00Z",
        unconfirmed: false,
      },
    ],
    [],
  );
  detail.library_tasks[0].files.status = "files_lost";
  const state = app({ detail: { body: detail } });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  expect(within(files).getByText("The eval's files are no longer kept.")).toBeInTheDocument();

  await userEvent.click(within(files).getByRole("button", { name: "Current (Git)" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Close duplicates\nNew line"));
  expect(state.treeRequests).toEqual(["?path=evals%2Fclose_duplicates&repository_id=47"]);

  await userEvent.click(within(files).getByRole("button", { name: "Compare" }));
  expect(
    within(files).getByText("The eval's files are no longer kept. Comparison requires available original files."),
  ).toBeInTheDocument();
  expect(within(files).queryByText("Added in Git")).toBeNull();
});

it("retries failed committed-file reads on Reload current files when the revision is unchanged and via file Retry in Compare", async () => {
  const user = userEvent.setup();
  const state = app({
    gitFiles: {
      [`${REV_1}:task/instruction.md`]: { status: 502, body: { detail: "GitHub transient failure" } },
    },
  });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  await user.click(within(files).getByRole("button", { name: "Current (Git)" }));
  expect(await within(files).findByText("GitHub transient failure")).toBeInTheDocument();

  // Recovery at the exact same revision: Reload current files must refetch the failed file query.
  state.gitFiles[`${REV_1}:task/instruction.md`] = {
    body: { path: "task/instruction.md", size: 22, binary: false, truncated: false, text: "# Recovered on REV_1" },
  };
  await user.click(within(files).getByRole("button", { name: "Reload current files" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Recovered on REV_1"));

  // In Compare mode, a failed committed file also recovers via file-level Retry or Reload current files.
  state.gitFiles[`${REV_1}:task/tests/test_outputs.py`] = { status: 502, body: { detail: "Compare fetch failed" } };
  await user.click(within(files).getByRole("button", { name: "Compare" }));
  await user.click(within(files).getByRole("button", { name: /task\/tests\/test_outputs\.py/ }));
  expect(await within(files).findByText("Compare fetch failed")).toBeInTheDocument();

  state.gitFiles[`${REV_1}:task/tests/test_outputs.py`] = {
    body: { path: "task/tests/test_outputs.py", size: 40, binary: false, truncated: false, text: "assert True\n" },
  };
  const comparePane = within(files).getByRole("region", { name: "Compare task/tests/test_outputs.py" });
  await user.click(within(comparePane).getByRole("button", { name: "Retry" }));
  expect(await within(comparePane).findByText("Displayed text matches (no visible differences).")).toBeInTheDocument();
});

it.each(["large rewrites", "distant edits"])("falls back on %s without computing a diff", async (scenario) => {
  const user = userEvent.setup();
  const diffSpy = vi.spyOn(textDiff, "diffSequence");
  const bigOrig = Array.from({ length: 4_000 }, (_, i) => `orig-line-${i}`).join("\n");
  const bigGit = scenario === "distant edits"
    ? bigOrig.replace("orig-line-0", "new first").replace("orig-line-3999", "new last")
    : Array.from({ length: 4_000 }, (_, i) => `git-line-${i}`).join("\n");

  app({
    origFiles: {
      "instruction.md": { body: { binary: false, truncated: false, text: bigOrig } },
    },
    gitFiles: {
      [`${REV_1}:task/instruction.md`]: {
        body: { path: "task/instruction.md", size: bigGit.length, binary: false, truncated: false, text: bigGit },
      },
    },
  });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  await user.click(within(files).getByRole("button", { name: "Compare" }));
  const instrPane = within(files).getByRole("region", { name: "Compare task/instruction.md" });
  expect(await within(instrPane).findByText("Modified")).toBeInTheDocument();
  expect(within(instrPane).getByText(/changed section is too large for an inline line diff/)).toBeInTheDocument();
  expect(instrPane.querySelectorAll("pre")).toHaveLength(0);
  expect(diffSpy).not.toHaveBeenCalled();
});

it("ranks confirmed publication receipts strictly by accept first, then newest timestamp", () => {
  /** Build one publication receipt fixture with optional field overrides. */
  const makePub = (over: Record<string, unknown>) => ({
    repository: "example-org/notes",
    repositoryId: 47,
    branch: "eval/branch",
    commit: "abc1234",
    path: "evals/default",
    pullRequest: null as string | null,
    action: "take" as string | null,
    at: "2026-12-24T10:00:00Z" as string | null,
    unconfirmed: false,
    ...over,
  });

  // 1. Confirmed accept beats newer confirmed setup PR.
  expect(
    selectCommittedTarget([
      makePub({ action: "setup", pullRequest: "https://github.com/example-org/notes/pull/99", path: "evals/setup", at: "2026-12-28T10:00:00Z" }),
      makePub({ action: "accept", pullRequest: "https://github.com/example-org/notes/pull/42", path: "evals/accepted", at: "2026-12-24T10:00:00Z" }),
    ])?.path,
  ).toBe("evals/accepted");

  // 2. Newer confirmed take (no PR) outranks older confirmed setup PR.
  expect(
    selectCommittedTarget([
      makePub({ action: "setup", pullRequest: "https://github.com/example-org/notes/pull/10", path: "evals/old", at: "2026-12-24T10:00:00Z" }),
      makePub({ action: "take", pullRequest: null, path: "evals/new", at: "2026-12-28T10:00:00Z" }),
    ])?.path,
  ).toBe("evals/new");

  // 3. Two confirmed accept receipts pick the newest timestamp.
  expect(
    selectCommittedTarget([
      makePub({ action: "accept", path: "evals/older-accept", at: "2026-12-24T10:00:00Z" }),
      makePub({ action: "accept", path: "evals/newer-accept", at: "2026-12-29T10:00:00Z" }),
    ])?.path,
  ).toBe("evals/newer-accept");

  // 4. Unconfirmed receipts and invalid evals/ paths are ignored.
  expect(
    selectCommittedTarget([
      makePub({ action: "accept", path: "evals/unconfirmed", unconfirmed: true }),
      makePub({ action: "accept", path: "evals/../escape" }),
      makePub({ action: "accept", path: "other/folder" }),
    ]),
  ).toBeNull();

  // 5. Legacy receipt without repositoryId falls back to repository name.
  expect(
    selectCommittedTarget([
      makePub({ action: "accept", repositoryId: null, repository: "example-org/legacy", path: "evals/legacy" }),
    ]),
  ).toEqual({ path: "evals/legacy", repositoryId: null, repository: "example-org/legacy" });
});

it("refetches the committed tree when re-entering Current (Git) from Original", async () => {
  const user = userEvent.setup();
  const state = app({
    gitFiles: {
      [`${REV_2}:task/instruction.md`]: {
        body: { path: "task/instruction.md", size: 22, binary: false, truncated: false, text: "# Updated on REV_2" },
      },
    },
  });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  await user.click(within(files).getByRole("button", { name: "Current (Git)" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Close duplicates\nNew line"));
  expect(state.treeRequests).toHaveLength(1);

  state.tree = { body: committedTree(REV_2) };
  await user.click(within(files).getByRole("button", { name: "Original" }));
  await user.click(within(files).getByRole("button", { name: "Current (Git)" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Updated on REV_2"));
  expect(state.treeRequests).toHaveLength(2);
});

it("handles 409 revision drift in Compare mode without a file Retry button and compares at the reloaded revision", async () => {
  const user = userEvent.setup();
  const state = app({
    gitFiles: {
      [`${REV_1}:task/instruction.md`]: { status: 409, body: { detail: `main has moved to ${REV_2}` } },
      [`${REV_2}:task/instruction.md`]: {
        body: { path: "task/instruction.md", size: 30, binary: false, truncated: false, text: "# Close duplicates\nOld line" },
      },
    },
  });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  await user.click(within(files).getByRole("button", { name: "Compare" }));
  const instrPane = await within(files).findByRole("region", { name: "Compare task/instruction.md" });
  expect(await within(instrPane).findByText(`main has moved to ${REV_2}`)).toBeInTheDocument();
  expect(within(instrPane).queryByRole("button", { name: "Retry" })).toBeNull();

  state.tree = { body: committedTree(REV_2) };
  await user.click(within(files).getByRole("button", { name: "Reload current files" }));
  expect(await within(files).findByText(/example-org\/notes · evals\/close_duplicates @ 22222222/)).toBeInTheDocument();
  const reloadedPane = within(files).getByRole("region", { name: "Compare task/instruction.md" });
  expect(await within(reloadedPane).findByText("Matches")).toBeInTheDocument();
  expect(within(reloadedPane).getByText("Displayed text matches (no visible differences).")).toBeInTheDocument();
});

it("keeps unprefixed default entrypoints for original files while preferring task/ prefixes for committed Git files", async () => {
  const user = userEvent.setup();
  app({
    detail: {
      body: libraryDetail(undefined, [
        { path: "task/instruction.md", size: 24, binary: false, truncated: false },
        { path: "instruction.md", size: 24, binary: false, truncated: false },
        { path: "task/tests/test_outputs.py", size: 20, binary: false, truncated: false },
        { path: "tests/test_outputs.py", size: 20, binary: false, truncated: false },
      ]),
    },
    origFiles: {
      "task/instruction.md": { body: { binary: false, truncated: false, text: "# Nested task instruction" } },
      "instruction.md": { body: { binary: false, truncated: false, text: "# Root original instruction" } },
      "task/tests/test_outputs.py": { body: { binary: false, truncated: false, text: "# nested test\n" } },
      "tests/test_outputs.py": { body: { binary: false, truncated: false, text: "# root test\n" } },
    },
    tree: {
      body: committedTree(REV_1, [
        { path: "instruction.md", size: 24 },
        { path: "task/instruction.md", size: 24 },
        { path: "tests/test_outputs.py", size: 20 },
        { path: "task/tests/test_outputs.py", size: 20 },
      ]),
    },
    gitFiles: {
      [`${REV_1}:instruction.md`]: {
        body: { path: "instruction.md", size: 24, binary: false, truncated: false, text: "# Unprefixed git file" },
      },
      [`${REV_1}:task/instruction.md`]: {
        body: { path: "task/instruction.md", size: 24, binary: false, truncated: false, text: "# Prefixed git instruction" },
      },
      [`${REV_1}:tests/test_outputs.py`]: {
        body: { path: "tests/test_outputs.py", size: 20, binary: false, truncated: false, text: "# unprefixed git test\n" },
      },
      [`${REV_1}:task/tests/test_outputs.py`]: {
        body: { path: "task/tests/test_outputs.py", size: 20, binary: false, truncated: false, text: "# prefixed git test\n" },
      },
    },
  });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Root original instruction"));

  await user.click(within(files).getByRole("button", { name: "Tests (2)" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# root test\n"));

  await user.click(within(files).getByRole("button", { name: "Current (Git)" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Prefixed git instruction"));

  await user.click(within(files).getByRole("button", { name: "Tests (2)" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# prefixed git test\n"));
});

it("keeps loaded REV_1 visible under a refresh alert when Reload current files fails and recovers on Retry", async () => {
  const user = userEvent.setup();
  const state = app({
    gitFiles: {
      [`${REV_2}:task/instruction.md`]: {
        body: { path: "task/instruction.md", size: 22, binary: false, truncated: false, text: "# Updated on REV_2" },
      },
    },
  });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  await user.click(within(files).getByRole("button", { name: "Current (Git)" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Close duplicates\nNew line"));

  state.tree = { status: 502, body: { detail: "GitHub refresh failed" } };
  await user.click(within(files).getByRole("button", { name: "Reload current files" }));
  const alert = await within(files).findByRole("alert");
  expect(within(alert).getByText("GitHub refresh failed")).toBeInTheDocument();
  expect(within(files).getByText(/example-org\/notes · evals\/close_duplicates @ 11111111/)).toBeInTheDocument();
  expect(files.querySelector("pre code")?.textContent).toBe("# Close duplicates\nNew line");

  state.tree = { body: committedTree(REV_2) };
  await user.click(within(alert).getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Updated on REV_2"));
  expect(within(files).getByText(/example-org\/notes · evals\/close_duplicates @ 22222222/)).toBeInTheDocument();
  expect(within(files).queryByRole("alert")).toBeNull();
});

it("retries a failed original-file read in Compare mode and renders the comparison result", async () => {
  const user = userEvent.setup();
  const state = app({
    origFiles: {
      "instruction.md": { status: 503, body: { detail: "Original file temporarily unavailable" } },
    },
  });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  await user.click(within(files).getByRole("button", { name: "Compare" }));
  const instrPane = await within(files).findByRole("region", { name: "Compare task/instruction.md" });
  expect(await within(instrPane).findByText("Original file temporarily unavailable")).toBeInTheDocument();

  state.origFiles["instruction.md"] = {
    body: { binary: false, truncated: false, text: "# Close duplicates\nNew line" },
  };
  await user.click(within(instrPane).getByRole("button", { name: "Retry" }));
  expect(await within(instrPane).findByText("Matches")).toBeInTheDocument();
  expect(within(instrPane).getByText("Displayed text matches (no visible differences).")).toBeInTheDocument();
});
