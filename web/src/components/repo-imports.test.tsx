import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import * as repoSources from "@/data/repo-sources-client";

import { RepoBenchmarkPanel } from "./repo-imports";

const SOURCE = "9b2f9c1e-3f0a-4a8e-9a55-2f4f5d0e6c11";
const BENCHMARK = "5d0c1e2f-0000-4000-8000-00000000c0de";
const NEWER = "11111111-0000-4000-8000-000000000001";
const OLDER = "22222222-0000-4000-8000-000000000002";

/** A source as `GET /repo-sources` returns it, kept on *benchmark*. */
function source(benchmark: string | null): repoSources.RepoSource {
  return {
    source_id: SOURCE,
    installation_id: 169715718,
    github_repo_id: 747019986,
    full_name: "davidbzyk/code_review",
    default_branch: "main",
    manifest_path: "ge.toml",
    created_at: "2026-10-09T18:00:00Z",
    benchmark_id: benchmark,
    current_import_id: benchmark ? NEWER : null,
  };
}

/** A finished import of one trusted folder at *commit*. */
function finished(importId: string, commit: string): repoSources.RepoImport {
  return {
    import_id: importId,
    source_id: SOURCE,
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

/** Render the panel for `BENCHMARK` under a fresh QueryClient. */
function mount(onMembersMoved = vi.fn()) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <RepoBenchmarkPanel
        benchmarkId={BENCHMARK}
        canWrite
        onMembersMoved={onMembersMoved}
      />
    </QueryClientProvider>,
  );
  return onMembersMoved;
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("RepoBenchmarkPanel", () => {
  it("backs the benchmark out to an earlier import and rereads its members", async () => {
    vi.spyOn(repoSources, "fetchRepoSources").mockResolvedValue([source(BENCHMARK)]);
    vi.spyOn(repoSources, "fetchRepoImports").mockResolvedValue([
      finished(NEWER, "b"),
      finished(OLDER, "a"),
    ]);
    const current = vi.spyOn(repoSources, "makeImportCurrent").mockResolvedValue({
      benchmark_id: BENCHMARK,
      source_id: SOURCE,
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

  it("shows nothing for a benchmark no repository keeps", async () => {
    const sources = vi
      .spyOn(repoSources, "fetchRepoSources")
      .mockResolvedValue([source(null)]);
    mount();
    await vi.waitFor(() => expect(sources).toHaveBeenCalled());
    expect(screen.queryByRole("region", { name: "Repository source" })).toBeNull();
  });
});
