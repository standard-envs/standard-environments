import { cleanup, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import * as repoSources from "@/data/repo-sources-client";
import * as benchmarks from "@/data/custom-benchmarks-client";
import { customBenchmark, TEST_TAXONOMY } from "@/data/custom-benchmarks.test-support";
import * as identity from "@/lib/identity-store";
import type { RunGroup } from "@/data/run-groups-client";
import { BENCHMARK_ID, member, renderDetail, serve } from "./custom-benchmark-detail.test-support";

const replace = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace, push: vi.fn() }), useSearchParams: () => new URLSearchParams(window.location.search), usePathname: () => window.location.pathname }));
vi.mock("@/components/prompts-workspace", () => ({
  /** Exercise the detail page's handoff after a queued prompt launch. */
  PromptsWorkspace: ({ onLaunched }: { onLaunched: (groups: RunGroup[]) => void }) => <button onClick={() => onLaunched([{ groupId: "new-group" } as RunGroup])}>Launch prompt</button>,
}));
vi.mock("../../../runs/benchmark-runs", () => ({ BenchmarkRuns: () => <p>Run progress</p> }));
vi.mock("@/components/benchmark-analyze", () => ({ BenchmarkAnalyze: () => <p>Analyze</p> }));
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("opens queued prompt launches in Runs without replacing completed comparisons", async () => {
  identity.setIdentity(identity.PRESETS.contributor);
  serve([member(1)]);
  // Prompts opens only on a benchmark whose read says it has prompts (#1402).
  vi.mocked(benchmarks.fetchCustomBenchmark).mockResolvedValue(customBenchmark({ taskCount: 1, hasPrompts: true }));
  vi.spyOn(benchmarks, "fetchTaxonomyRegistry").mockResolvedValue(TEST_TAXONOMY);
  vi.spyOn(repoSources, "fetchRepoSources").mockResolvedValue([{
    source_id: "1f0e2d3c-4b5a-4968-8776-655443322110", installation_id: 7, github_repo_id: 9,
    full_name: "org/repo", default_branch: "main", manifest_path: "se.toml", created_at: "2026-10-11T00:00:00Z",
    snapshot: null, snapshot_stale_at: null,
    benchmarks: [{ manifest_path: "se.toml", benchmark_id: BENCHMARK_ID, current_import_id: null }],
  }]);
  vi.spyOn(repoSources, "fetchRepoImports").mockResolvedValue([]);
  window.history.replaceState(null, "", "/?view=prompts&compare=completed&baseline=completed");
  renderDetail("prompts");
  await userEvent.setup().click(await screen.findByRole("button", { name: "Launch prompt" }));
  expect(window.location.search).toBe("?view=runs&compare=completed&baseline=completed&group=new-group");
  expect(replace).not.toHaveBeenCalled();
});
