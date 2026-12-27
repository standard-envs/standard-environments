import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import * as repoSources from "@/data/repo-sources-client";
import * as benchmarks from "@/data/custom-benchmarks-client";
import { customBenchmark, TEST_TAXONOMY } from "@/data/custom-benchmarks.test-support";
import * as identity from "@/lib/identity-store";
import * as groups from "@/data/run-groups-client";
import * as plans from "@/data/team-plans-client";
import * as startEnv from "@/data/start-env-client";
import * as api from "@/data/client";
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

it("submits the full benchmark as one package group with every version pinned", async () => {
  identity.setIdentity(identity.PRESETS.contributor);
  const rows = [member(1), member(2)].map((row) => ({ ...row, task: { ...row.task, tags: ["team-harness"] } }));
  serve(rows);
  vi.spyOn(benchmarks, "fetchTaxonomyRegistry").mockResolvedValue(TEST_TAXONOMY);
  vi.spyOn(repoSources, "fetchRepoSources").mockResolvedValue([]);
  vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(groups, "fetchRunGroupLaneReadiness").mockResolvedValue({ lanes: [{
    provider: "gcpbatch", label: "Batch", description: "Batch", acceptsDrafts: true, ready: true, reason: null,
  }] });
  vi.spyOn(plans, "preview").mockImplementation(async ({ tasks }) => ({
    tasks: Object.fromEntries(Object.keys(tasks).map((id) => [id, {
      members: [{ name: "local", cli: "script", start: "now", model: null, role: null, reasoning: null,
        model_in_command: false, reasoning_in_command: false }],
      trials: "1", lineups: "1", pricing: null, compute: null, experiment: "", has_start_sh: true,
    }])), trials: String(Object.keys(tasks).length),
  }));
  vi.spyOn(startEnv, "fetchStartEnv").mockResolvedValue({ names: [], logins: [], agent_logins: [], judge_logins: [] });
  const submit = vi.spyOn(groups, "submitRunGroup").mockResolvedValue({ groupId: "one-group" } as RunGroup);
  renderDetail();
  fireEvent.click(await screen.findByLabelText("Select Task 1"));
  fireEvent.click(screen.getByLabelText("Select Task 2"));
  const launch = await screen.findByRole("button", { name: "Launch" });
  await waitFor(() => expect(launch).toBeEnabled());
  fireEvent.click(launch);
  expect(await screen.findByRole("link", { name: "one-group" })).toBeVisible();
  expect(submit.mock.calls.map(([input]) => input.selection)).toEqual([{ mode: "all" }]);
  expect(Object.keys(submit.mock.calls[0][0].run.packages ?? {})).toEqual(rows.map((row) => row.task.id));
});
