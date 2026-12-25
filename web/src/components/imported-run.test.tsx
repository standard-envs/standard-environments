import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { CompletedRunsTable } from "@/app/(app)/benchmarks/completed-runs-table";
import uploaded from "@/data/__fixtures__/uploaded-run.json";
import { familyTotals } from "@/data/run-family-totals";
import { configurationTotalKey, fetchTaskRunBatch, type ConfigurationTotal, type Run } from "@/data/runs-client";
import type { ZeroRunRow } from "@/lib/zero-run-types";

const TASK = "00000001-ccea-4887-b7f7-d8e53cd0d2f3";
const EXECUTED = `sha256:deadbeef${"0".repeat(56)}`;
/** Attempt `n`'s trial id. */
const trial = (n: number) => `55555555-5555-4555-8555-00000000000${n}`;

/** An owner's imported attempt as `RunRead` carries it, newest first by `n`. */
function wire(n: number, imported: object = {}, run: object = {}) {
  return {
    job_id: `3990fc52-2a51-4a02-9a8a-00000000000${n}`, task_id: TASK, task_name: "user-model-1", task_version: 2 as number | null, task_org: "rex",
    agents: ["claude-code"], models: ["unknown"], status: "succeeded", cost_usd: null, submitted_at: "2026-12-20T02:15:00Z",
    submitted_by: "viewer", evaluation_configurations: [], trial_ids: [trial(n)], best_reward: 1, solved: true,
    trial_rewards: { [trial(n)]: 1 } as Record<string, number>,
    imported: {
      trial_id: trial(n), source_trial_id: null, label: null, version: 2, executed: EXECUTED, grader: "g1",
      earned: 5, available: 5, models: ["opus", "sonnet"], usage_usd: 1.25, unpriced: 0, comparison: "sha256:lineup-a", ...imported,
    },
    ...run,
  };
}

/** The same attempt with a failing grade. */
const failing = (n: number, earned: number, imported: object = {}, run: object = {}) =>
  wire(n, { earned, ...imported }, { best_reward: earned / 5, solved: false, trial_rewards: { [trial(n)]: earned / 5 }, ...run });

const RECORDS = [
  wire(1, { unpriced: 2 }),
  failing(2, 4),
  failing(3, 3, { label: "regrade", source_trial_id: trial(4) }, { retry_of_trial_id: trial(4) }),
  failing(4, 2, {}, { trial_ids: [], trial_rewards: {} }),
  wire(5, { comparison: "sha256:lineup-b", models: ["haiku"] }),
  failing(6, 0, { label: "control", comparison: null }),
  wire(7, { label: "partial", comparison: null, earned: null, available: null }, { best_reward: null, solved: null, trial_rewards: {} }),
  wire(8, { version: null, comparison: null, label: "ungraded", earned: null, usage_usd: null }, { task_version: null, best_reward: null, solved: null, trial_rewards: {} }),
  wire(9, { earned: null, available: null }, { status: "failed", best_reward: null, solved: null, trial_rewards: {} }),
];

/** The totals `task_run_totals` answers for RECORDS, written out rather than computed. */
const TOTALS = [
  { task_id: TASK, configuration_digest: "sha256:lineup-a", trial_count: 3, graded_count: 3, success_count: 1, best_reward: 1, best_trial_id: trial(1), pass_at_k: { "1": 1 / 3, "2": 2 / 3, "3": 1 } },
  { task_id: TASK, configuration_digest: "sha256:lineup-b", trial_count: 1, graded_count: 1, success_count: 1, best_reward: 1, best_trial_id: trial(5), pass_at_k: { "1": 1 } },
];

/** A record as the owner's replica holds it, its outcome in the part the owner's key opens. */
function stored(record: ReturnType<typeof wire>): ZeroRunRow {
  const { trial_rewards: rewards, ...row } = record;
  return {
    jobId: record.job_id, submittedAt: 0, statusRank: 4, hasReward: record.best_reward !== null, bestReward: record.best_reward, graded: true, row,
    outcomeParts: [{ outcomes: Object.fromEntries(record.trial_ids.map((id) => [id, {
      configuration: null, eligible: false, graded: record.best_reward !== null, solved: record.solved, reward: rewards[id] ?? null, grades: [],
    }])) }],
  };
}

/** Render a family's grouped table and return its rows below the header. */
function rows(runs: readonly Run[], totals?: ReadonlyMap<string, ConfigurationTotal>) {
  const { container } = render(<QueryClientProvider client={new QueryClient()}>
    <CompletedRunsTable ariaLabel="Graded runs" showVersion groupRounds runs={runs} totals={totals} />
  </QueryClientProvider>);
  return within(container).getAllByRole("row").slice(1);
}

/** RECORDS as Zero's fold answers them. */
function fromZero() {
  const { runs, totals } = familyTotals(RECORDS.map(stored));
  return rows(runs, totals);
}

afterEach(() => vi.unstubAllGlobals());

it("lists each lineup's counted attempts together and every other import on its own row", () => {
  const listed = fromZero();
  expect(listed).toHaveLength(7);
  const [lineupA, original, lineupB, control, partial, unknown, failed] = listed;
  // Two of lineup A's three attempts failed, so a pooled lineup B would move these rates.
  expect(within(lineupA).getByRole("button", { name: "3 trials" })).toBeInTheDocument();
  expect(lineupA).toHaveTextContent("v2");
  expect(lineupA).toHaveTextContent("opus + sonnet");
  expect(lineupA).toHaveTextContent("5/5");
  expect(lineupA).toHaveTextContent("33.33%");
  expect(lineupA).toHaveTextContent("66.67%");
  expect(lineupA).toHaveTextContent("$1.25 · partial");
  expect(lineupB).toHaveTextContent("haiku");
  expect(lineupB).toHaveTextContent("100.00%");
  expect(lineupB).not.toHaveTextContent("partial");
  expect(original).toHaveTextContent("2/5");
  expect(control).toHaveTextContent("0/5control");
  expect(partial).toHaveTextContent("—partial");
  expect(unknown).toHaveTextContent("ungraded");
  expect(unknown).toHaveTextContent("Not recorded");
  // Review finding shown invalid: the spec shows the digest here, as it says which task ran (STA-1077C).
  expect(within(unknown).getByText("deadbeef")).toHaveAttribute("title", EXECUTED);
  expect(failed).toHaveTextContent("error");
  for (const alone of [original, control, partial, unknown, failed]) expect(alone).not.toHaveTextContent("%");
});

it("shows the same rows from Zero and from REST", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
    tasks: [{ task_id: TASK, items: RECORDS, has_more: false, limit: 20, offset: 0, configurations: TOTALS }],
  }))));
  const page = (await fetchTaskRunBatch([TASK], 20))!.get(TASK)!;
  const rest = rows(page.items, new Map(page.configurations.map((total) => [configurationTotalKey(total.taskId, total.configurationDigest), total])));
  expect(rest.map((row) => row.textContent)).toEqual(fromZero().map((row) => row.textContent));
  // Import spend is shown, never folded into the run's own cost.
  expect(page.items.every((run) => run.costUsd === null)).toBe(true);
});

it("shows the best attempt's points and spend from REST before the page that lists it loads", async () => {
  const best = RECORDS[0];
  const summary = { started_at: null, finished_at: null, agent: "claude-code", agent_version: null, model: "unknown", reasoning_efforts: [],
    cost_usd: null, retained_metrics: null, imported: best.imported };
  vi.stubGlobal("fetch", vi.fn((url: string) => Promise.resolve(Response.json(String(url).endsWith("/runs/trial-summaries")
    ? { [trial(1)]: summary }
    : { tasks: [{ task_id: TASK, items: RECORDS.slice(1, 3), has_more: true, limit: 2, offset: 0, configurations: TOTALS }] }))));
  const page = (await fetchTaskRunBatch([TASK], 2))!.get(TASK)!;
  const [lineupA] = rows(page.items, new Map(page.configurations.map((total) => [configurationTotalKey(total.taskId, total.configurationDigest), total])));
  // No attempt recorded its start, and none is dated by its upload while the best one loads.
  expect(lineupA.querySelector("time")).toBeNull();
  expect(await within(lineupA).findByText("5/5")).toBeInTheDocument();
  expect(lineupA).toHaveTextContent("$1.25 · partial");
  expect(lineupA.textContent).toBe(fromZero()[0].textContent);
});

it.each([
  ["proven", "v1", "2026-01-05T09:00:00Z", "30:00"],
  ["unknown", "Version unknown", "2026-01-05T09:00:00Z", "30:00"],
  ["untimed", "v1", null, null],
] as const)("shows the version and times the API reads from an uploaded run: %s", (kind, version, ran, elapsed) => {
  const { imported, ...run } = uploaded[kind];
  const { runs, totals } = familyTotals([stored(wire(1, imported, run))]);
  const [row] = rows(runs, totals);
  expect(within(row).getByText(version)).toBeInTheDocument();
  expect(row).toHaveTextContent("1/1");
  // An upload with no start says so rather than showing the day it was uploaded.
  const [date, , runtime] = within(row).getAllByRole("cell");
  expect(date.querySelector("time")?.getAttribute("datetime") ?? null).toBe(ran);
  expect(date).toHaveTextContent(ran ? "2026-01-05" : /^—$/);
  expect(runtime.textContent).toBe(elapsed ?? "—");
});

it("links a regrade to its original, and keeps the original's own run open", async () => {
  const [lineupA, original] = fromZero();
  expect(within(original).getByRole("link", { name: "View run" })).toHaveAttribute("href", `/trials/${trial(4)}`);
  expect(within(lineupA).queryByRole("link", { name: "regrade" })).not.toBeInTheDocument();
  await userEvent.click(within(lineupA).getByRole("button", { name: "3 trials" }));
  const regrade = screen.getByRole("link", { name: "regrade" });
  expect(regrade).toHaveAttribute("href", `/trials/${trial(4)}`);
  expect(regrade.closest("tr")).toHaveTextContent("3/5");
});

it("renders a hosted run the same whether its row says imported null or leaves it out", async () => {
  const config = { digest: EXECUTED, model_provider: "openai", model_name: "gpt-6.1", harness: "codex", harness_version: "1", reasoning_effort: "high",
    agent_options: {}, judge: { backend: "openai", model: "gpt-6.1", effort: "high" } };
  const hosted = { ...wire(1), task_version: 3, models: ["gpt-6.1"], cost_usd: 0.36, evaluation_configurations: [config], imported: null };
  const without: Record<string, unknown> = { ...hosted };
  delete without.imported;
  const read = async (item: object) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ tasks: [{ task_id: TASK, items: [item], has_more: false, limit: 20, offset: 0 }] }))));
    return rows((await fetchTaskRunBatch([TASK], 20))!.get(TASK)!.items);
  };
  const [explicit] = await read(hosted);
  expect(explicit).toHaveTextContent("v3");
  // It was submitted here, so with no start yet it shows when.
  expect(explicit.querySelector("time")).toHaveAttribute("datetime", hosted.submitted_at);
  expect(explicit).toHaveTextContent("1.00");
  expect(explicit).not.toHaveTextContent("5/5");
  expect((await read(without))[0].innerHTML).toBe(explicit.innerHTML);
});
