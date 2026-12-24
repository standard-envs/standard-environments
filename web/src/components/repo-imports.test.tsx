import { QueryClient } from "@tanstack/react-query";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import * as datasetApi from "@/data/dataset-client";
import * as repoSources from "@/data/repo-sources-client";


import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";
import { RepoBenchmarkPanel } from "./repo-imports";

const SOURCE = "9b2f9c1e-3f0a-4a8e-9a55-2f4f5d0e6c11";
const BENCHMARK = "5d0c1e2f-0000-4000-8000-00000000c0de";
const NEWER = "11111111-0000-4000-8000-000000000001";
const OLDER = "22222222-0000-4000-8000-000000000002";
/** The eval set the benchmark keeps, and another set of the same repository. */
const SET = "packages/plugins/code-review/se.toml";
const OTHER_SET = "packages/plugins/run-analysis/se.toml";

/** A source as `GET /repo-sources` returns it, its set `SET` kept on *benchmark*. */
function source(benchmark: string | null): repoSources.RepoSource {
  return {
    source_id: SOURCE,
    installation_id: 169715718,
    github_repo_id: 747019986,
    full_name: "davidbzyk/code_review",
    default_branch: "main",
    manifest_path: "se.toml",
    created_at: "2026-10-09T18:00:00Z",
    snapshot: null,
    snapshot_stale_at: null,
    benchmarks: benchmark
      ? [{ manifest_path: SET, benchmark_id: benchmark, current_import_id: NEWER }]
      : [],
  };
}

/** A finished import of one trusted folder of *set* at *commit*. */
function finished(importId: string, commit: string, set = SET): repoSources.RepoImport {
  return {
    import_id: importId,
    source_id: SOURCE,
    manifest_path: set,
    commit_sha: commit.repeat(40).slice(0, 40),
    state: "done",
    reason: null,
    created_at: "2026-10-10T18:00:00Z",
    finished_at: "2026-10-10T18:01:00Z",
    tasks: [
      {
        path: "evals/tasks/vo-t01",
        state: "done",
        task_id: "00000000-0000-4000-8000-000000000000",
        trusted: true,
        reason: null,
      },
    ],
  };
}

/** Render the panel for `BENCHMARK` under a fresh QueryClient and a fake live stream. */
function mount(onMembersMoved = vi.fn(), client = newClient()) {
  installFakeEventSource();
  render(
    <LiveQueryProvider client={client}>
      
        <RepoBenchmarkPanel
          benchmarkId={BENCHMARK}
          canWrite
          onMembersMoved={onMembersMoved}
        />
      
    </LiveQueryProvider>,
  );
  return onMembersMoved;
}

/** A QueryClient that does not retry. */
function newClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

/** *item* still reading its one folder. */
function running(item: repoSources.RepoImport): repoSources.RepoImport {
  return {
    ...item,
    state: "running",
    finished_at: null,
    tasks: item.tasks.map((task) => ({ ...task, state: "pending", task_id: null, trusted: false })),
  };
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("RepoBenchmarkPanel", () => {
  it("reads an imported task's start sheet only once its folder is opened", async () => {
    vi.spyOn(repoSources, "fetchRepoSources").mockResolvedValue([source(BENCHMARK)]);
    vi.spyOn(repoSources, "fetchRepoImports").mockResolvedValue([finished(NEWER, "b")]);
    const sheet = vi.spyOn(datasetApi, "fetchTaskStartSheet").mockResolvedValue([
      { heading: "Keys", text: "Missing: TOKEN.", fix: "Add one." },
    ]);
    const user = userEvent.setup();
    mount();

    await user.click(await screen.findByText("Start sheet"));
    expect(sheet).not.toHaveBeenCalled();
    await user.click(screen.getByText("evals/tasks/vo-t01"));

    expect(await screen.findByText("Missing: TOKEN.")).toBeInTheDocument();
    expect(sheet).toHaveBeenCalledWith("00000000-0000-4000-8000-000000000000", expect.anything());
  });

  it("backs the benchmark out to an earlier import and rereads its members", async () => {
    vi.spyOn(repoSources, "fetchRepoSources").mockResolvedValue([source(BENCHMARK)]);
    vi.spyOn(repoSources, "fetchRepoImports").mockResolvedValue([
      finished(NEWER, "b"),
      finished(OLDER, "a"),
    ]);
    const current = vi.spyOn(repoSources, "makeImportCurrent").mockResolvedValue({
      benchmark_id: BENCHMARK,
      source_id: SOURCE,
      manifest_path: SET,
      import_id: OLDER,
    });
    const user = userEvent.setup();
    const moved = mount();

    const table = await screen.findByRole("table", { name: "Imports" });
    const [newer, older] = within(table).getAllByRole("row").slice(1);
    expect(within(newer).getByText("current")).toBeInTheDocument();
    expect(within(newer).queryByRole("button", { name: "Make current" })).toBeNull();
    await user.click(within(older).getByRole("button", { name: "Make current" }));

    expect(current).toHaveBeenCalledWith(SOURCE, OLDER);
    await vi.waitFor(() => expect(moved).toHaveBeenCalled());
  });

  it("lists and imports only the eval set the benchmark keeps", async () => {
    vi.spyOn(repoSources, "fetchRepoSources").mockResolvedValue([source(BENCHMARK)]);
    vi.spyOn(repoSources, "fetchRepoImports").mockResolvedValue([
      finished(OLDER, "c", OTHER_SET),
      finished(NEWER, "b"),
    ]);
    const start = vi
      .spyOn(repoSources, "startRepoImport")
      .mockResolvedValue(finished(OLDER, "d"));
    const user = userEvent.setup();
    mount();

    const table = await screen.findByRole("table", { name: "Imports" });
    expect(within(table).getAllByRole("row").slice(1)).toHaveLength(1);
    expect(screen.getByText(SET)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Import newest commit" }));

    expect(start).toHaveBeenCalledWith(SOURCE, SET);
  });

  it("shows nothing for a benchmark no repository keeps", async () => {
    vi.spyOn(repoSources, "fetchRepoSources").mockResolvedValue([source(null)]);
    const client = newClient();
    mount(vi.fn(), client);
    // Wait for the sources to settle, so absence is not just "not loaded yet".
    await vi.waitFor(() =>
      expect(client.getQueryState(["repo-sources", "dev-contributor"])?.status).toBe("success"),
    );
    expect(screen.queryByRole("region", { name: "Repository source" })).toBeNull();
  });

  it("says when the repositories could not be read, with a Retry, instead of nothing", async () => {
    const read = vi
      .spyOn(repoSources, "fetchRepoSources")
      .mockRejectedValueOnce(new Error("Service Unavailable"))
      .mockResolvedValue([source(BENCHMARK)]);
    const user = userEvent.setup();
    mount();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Could not check whether a repository keeps this benchmark.");
    await user.click(within(alert).getByRole("button", { name: "Retry" }));

    expect(await screen.findByRole("region", { name: "Repository source" })).toBeInTheDocument();
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("says when the import history could not be read, with a Retry", async () => {
    vi.spyOn(repoSources, "fetchRepoSources").mockResolvedValue([source(BENCHMARK)]);
    const read = vi
      .spyOn(repoSources, "fetchRepoImports")
      .mockRejectedValueOnce(new Error("Service Unavailable"))
      .mockResolvedValue([finished(NEWER, "b")]);
    const user = userEvent.setup();
    mount();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The import history could not be read.");
    await user.click(within(alert).getByRole("button", { name: "Retry" }));

    expect(await screen.findByRole("table", { name: "Imports" })).toBeInTheDocument();
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("re-reads a running import on its change, never on a timer, and rereads the members once it finishes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.spyOn(repoSources, "fetchRepoSources").mockResolvedValue([source(BENCHMARK)]);
    const imports = vi
      .spyOn(repoSources, "fetchRepoImports")
      .mockResolvedValueOnce([running(finished(NEWER, "b"))])
      .mockResolvedValue([finished(NEWER, "b")]);
    const moved = mount();

    expect(await screen.findByText("importing · 0 of 1 read")).toBeInTheDocument();
    expect(moved).not.toHaveBeenCalled();
    const reads = imports.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(imports).toHaveBeenCalledTimes(reads);
    const [subject] = streamSubjects();
    expect(subject).toMatch(/^repo_imports:/);
    await act(async () => { emitChange([subject!]); });

    expect(await screen.findByText("1 of 1 read")).toBeInTheDocument();
    expect(moved).toHaveBeenCalledTimes(1);
    // A finished import stops listening.
    expect(streamSubjects()).toEqual([]);
  });

  it("rereads the members after an import it started, even one never seen running", async () => {
    vi.spyOn(repoSources, "fetchRepoSources").mockResolvedValue([source(BENCHMARK)]);
    const imports = vi
      .spyOn(repoSources, "fetchRepoImports")
      .mockResolvedValueOnce([finished(OLDER, "a")])
      .mockResolvedValue([finished(NEWER, "b"), finished(OLDER, "a")]);
    vi.spyOn(repoSources, "startRepoImport").mockResolvedValue(finished(NEWER, "b"));
    const user = userEvent.setup();
    const moved = mount();

    await user.click(await screen.findByRole("button", { name: "Import newest commit" }));

    await vi.waitFor(() => expect(moved).toHaveBeenCalledTimes(1));
    expect(imports.mock.calls.length).toBeGreaterThan(1);
  });

  it("keeps watching an import whose start names a link from before eval sets", async () => {
    const legacy = { ...source(BENCHMARK), benchmarks: [{ ...source(BENCHMARK).benchmarks[0]!, manifest_path: null }] };
    vi.spyOn(repoSources, "fetchRepoSources")
      .mockResolvedValueOnce([legacy])
      .mockResolvedValue([source(BENCHMARK)]);
    vi.spyOn(repoSources, "fetchRepoImports").mockImplementation(async (_id, path) =>
      path === null ? [{ ...finished(OLDER, "a"), manifest_path: null }] : [finished(NEWER, "b")],
    );
    vi.spyOn(repoSources, "startRepoImport").mockResolvedValue(finished(NEWER, "b"));
    const user = userEvent.setup();
    const moved = mount();

    await user.click(await screen.findByRole("button", { name: "Import newest commit" }));

    // The start names the link's set, so the panel follows it to the import it began.
    await vi.waitFor(() => expect(moved).toHaveBeenCalledTimes(1));
  });

  it("shows the reason a finished import gives, such as a benchmark it could not move", async () => {
    vi.spyOn(repoSources, "fetchRepoSources").mockResolvedValue([source(BENCHMARK)]);
    vi.spyOn(repoSources, "fetchRepoImports").mockResolvedValue([
      { ...finished(NEWER, "b"), reason: "the benchmark was not moved: it is archived" },
    ]);
    mount();

    expect(
      await screen.findByText(/· the benchmark was not moved: it is archived/),
    ).toBeInTheDocument();
  });

  it("names a failed import's reason and the folders to look at", async () => {
    vi.spyOn(repoSources, "fetchRepoSources").mockResolvedValue([source(BENCHMARK)]);
    const failed: repoSources.RepoImport = {
      ...finished(NEWER, "b"),
      state: "failed",
      reason: "1 of 1 task folders failed",
      tasks: [
        {
          path: "evals/tasks/vo-t01",
          state: "failed",
          task_id: null,
          trusted: false,
          reason: "links and submodules cannot be imported: shortcut",
        },
      ],
    };
    vi.spyOn(repoSources, "fetchRepoImports").mockResolvedValue([failed]);
    mount();

    expect(
      await screen.findByText(/0 of 1 read · 1 of 1 task folders failed/),
    ).toBeInTheDocument();
    expect(
      screen.getByText("evals/tasks/vo-t01: links and submodules cannot be imported: shortcut"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Make current" })).toBeNull();
  });

  /** The import list sizes to its header and four newest rows and keeps the rest scrollable. */
  it("fits the header and the four newest imports, scrolling for the rest", async () => {
    vi.spyOn(repoSources, "fetchRepoSources").mockResolvedValue([source(BENCHMARK)]);
    vi.spyOn(repoSources, "fetchRepoImports").mockResolvedValue(
      ["f", "e", "d", "c", "b", "a"].map((commit, index) =>
        finished(index === 0 ? NEWER : `${index}${OLDER.slice(1)}`, commit),
      ),
    );
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
      this: HTMLElement,
    ) {
      return { height: this.tagName === "THEAD" ? 20 : 30 } as DOMRect;
    });
    mount();

    const table = await screen.findByRole("table", { name: "Imports" });
    expect(within(table).getAllByRole("row")).toHaveLength(7);
    expect(screen.getByRole("region", { name: "Import history" })).toHaveStyle({
      maxHeight: "140px",
    });
  });

  it("keeps cached repository and imports beside alerts when refreshes fail", async () => {
    vi.spyOn(repoSources, "fetchRepoSources")
      .mockResolvedValueOnce([source(BENCHMARK)])
      .mockRejectedValue(new Error("Service Unavailable"));
    vi.spyOn(repoSources, "fetchRepoImports")
      .mockResolvedValueOnce([finished(NEWER, "b")])
      .mockRejectedValue(new Error("Service Unavailable"));
    const client = newClient();
    mount(vi.fn(), client);

    expect(await screen.findByRole("table", { name: "Imports" })).toBeInTheDocument();

    await act(async () => {
      await client.refetchQueries();
    });

    expect(screen.getByRole("table", { name: "Imports" })).toBeInTheDocument();
    await vi.waitFor(() => {
      const alerts = screen.getAllByRole("alert");
      expect(alerts.map((node) => node.textContent)).toEqual(
        expect.arrayContaining([
          expect.stringContaining("Could not check whether a repository keeps this benchmark."),
          expect.stringContaining("The import history could not be read."),
        ]),
      );
    });
  });
});
