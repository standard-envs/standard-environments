import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { readFileSync } from "node:fs";
import type { ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import * as reviewsApi from "@/data/human-reviews-client";
import * as namesApi from "@/data/person-names-client";
import { answerNames } from "@/data/person-names.test-support";
import type { ConfigurationTotal, Run } from "@/data/runs-client";
import * as runsApi from "@/data/runs-client";
import * as identityStore from "@/lib/identity-store";
import { displayModelName } from "@/lib/self-hosted";
import { retainedMetricsSchema } from "@/lib/retained-metrics";

import {
  CompletedRunsTable,
  runContinuationLabel,
  runSkillOverlayLabel,
  runSamplingLabel,
  runModelLabel,
  runReasoningLabel,
} from "./completed-runs-table";

const LEGACY = "openai/sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66";

/** The server's totals for `taskId`'s configuration `digest`, keyed as the panel keys them. */
function totals(taskId: string, digest: string, overrides: Partial<ConfigurationTotal> = {}) {
  const total: ConfigurationTotal = {
    taskId, configurationDigest: digest, trialCount: 1, gradedCount: 1, successCount: 1,
    bestReward: 1, bestTrialId: null, passAtK: { "1": 1 }, ...overrides,
  };
  return new Map([[runsApi.configurationTotalKey(taskId, digest), total]]);
}

/** A self-hosted opencode run as `runFromWire` maps the `/runs` row. */
function run(overrides: Partial<Run> = {}): Run {
  return {
    jobId: "1a2b3c4d-0000-4000-8000-000000000001",
    taskId: null,
    taskName: null,
    taskVersion: null,
    org: null,
    dataset: null,
    agent: "opencode",
    model: LEGACY,
    reasoningEfforts: ["provider_default"],
    status: "succeeded",
    cancelRequestedAt: null,
    reward: 1,
    costUsd: 0,
    lastError: null,
    failureStage: null,
    failureReason: null,
    failureRetryable: null,
    retryOfJobId: null,
    retryOfTrialId: null,
    replacedByJobId: null,
    replacedByJobStatus: null,
    submittedAt: "2026-09-16T10:00:00Z",
    startedAt: null,
    finishedAt: null,
    submittedBy: "dev-contributor",
    trialIds: [],
    evaluationConfigurations: [],
    ...overrides,
  };
}

describe("runModelLabel", () => {
  it("labels a self-hosted run with its frozen quant", () => {
    expect(runModelLabel(run({ modelQuantization: "UD-IQ1_M" }))).toBe(
      `${LEGACY.slice("openai/".length)} · UD-IQ1_M`,
    );
    // An alias that already names the build is not labelled twice.
    const named = "sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-ud-iq1-m";
    expect(runModelLabel(run({ model: `openai/${named}`, modelQuantization: "UD-IQ1_M" }))).toBe(
      named,
    );
  });
});

describe("self-hosted model cell", () => {
  const NEMOTRON = "NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF";
  // Shapes the `/runs` rows carry for a codex run and its resolved configuration.
  const codex = () => run({
    agent: "codex",
    model: `openai/self-hosted/unsloth/${NEMOTRON}`,
    modelQuantization: "UD-Q4_K_XL",
    modelSampling: { temperature: 0.65, top_p: 0.95 },
    evaluationConfigurations: [{
      digest: "sha256:" + "b".repeat(64), modelProvider: "self-hosted", modelName: `unsloth/${NEMOTRON}`,
      modelQuantization: "UD-Q4_K_XL", harness: "codex", harnessVersion: "0.163.0", reasoningEffort: "provider_default",
      agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null },
    }],
  });

  it("names a routed self-hosted model once", () => {
    expect(runModelLabel(codex())).toBe(`${NEMOTRON} · UD-Q4_K_XL`);
  });

  it("keeps the frozen settings behind a toggle", async () => {
    renderTable(<CompletedRunsTable ariaLabel="Runs" runs={[codex()]} />);
    expect(screen.queryByText("temperature 0.65 · top_p 0.95")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: `${NEMOTRON} · UD-Q4_K_XL` }));
    expect(screen.getByText("temperature 0.65 · top_p 0.95")).toBeInTheDocument();
  });
});

describe("runReasoningLabel", () => {
  it("shows the model's derived reasoning instead of provider default", () => {
    const label = (modelReasoning: Run["modelReasoning"]) =>
      runReasoningLabel(run({ modelReasoning }));
    expect(label({ supports: true, defaultEffort: "high" })).toBe("model default: high");
    expect(label({ supports: true, defaultEffort: null })).toBe(
      "model default (reasoning)",
    );
    expect(label({ supports: null, defaultEffort: null })).toBe("model default");
    // A default whose own log named no level reads the shared label, never the raw request.
    expect(runReasoningLabel(run({ model: "gpt-5.4" }))).toBe("default effort");
  });

  it("labels a resolved configuration's effort the same way as the run's", () => {
    // Review: the configuration read "provider default" beside "model default: high".
    const configuration = {
      digest: "sha256:" + "a".repeat(64),
      modelProvider: "openai",
      modelName: LEGACY,
      modelQuantization: "UD-IQ1_M",
      harness: "opencode",
      harnessVersion: "1.0.0",
      reasoningEffort: "provider_default",
      agentOptions: {},
      judge: { backend: "none", model: "", effort: "", modelQuantization: null },
    } as unknown as NonNullable<Run["evaluationConfigurations"]>[number];
    expect(
      runReasoningLabel(
        run({
          modelReasoning: { supports: true, defaultEffort: "high" },
          evaluationConfigurations: [configuration],
        }),
      ),
    ).toBe("model default: high");
  });
});

describe("runSamplingLabel", () => {
  it("names the sampling a run froze and stays silent for the server default", () => {
    expect(runSamplingLabel(run())).toBeNull();
    expect(runSamplingLabel(run({ modelSampling: {} }))).toBeNull();
    expect(
      runSamplingLabel(run({ modelSampling: { temperature: 0.6, top_p: 0.95 } })),
    ).toBe("temperature 0.6 · top_p 0.95");
  });

  it("lists a Studio run's load settings and lanes after its sampling", () => {
    expect(
      runSamplingLabel(
        run({
          modelSampling: { temperature: 0.6 },
          modelLoadSettings: {
            cache_type_kv: "q8_0",
            speculative_type: "off",
            llama_extra_args: ["--top-k", "1"],
          },
          modelParallelSlots: 2,
        }),
      ),
    ).toBe(
      "temperature 0.6 · cache_type_kv q8_0 · speculative_type off · llama_extra_args --top-k 1 · lanes 2",
    );
    expect(runSamplingLabel(run({ modelLoadSettings: {} }))).toBeNull();
  });

  it("shows a run's frozen reasoning as its effort, not as a parameter", () => {
    const frozen = run({
      modelReasoning: { supports: true, defaultEffort: null },
      modelSampling: { temperature: 0.6, reasoning: "off" },
      reasoningEfforts: ["provider_default"],
    });
    expect(runReasoningLabel(frozen)).toBe("off");
    expect(runSamplingLabel(frozen)).toBe("temperature 0.6");
    expect(runSamplingLabel(run({ modelSampling: { reasoning: "on" } }))).toBeNull();
    // A run from before reasoning was frozen still says what the server stated.
    expect(
      runReasoningLabel(
        run({
          modelReasoning: { supports: true, defaultEffort: null },
          reasoningEfforts: ["provider_default"],
        }),
      ),
    ).toBe("model default (reasoning)");
  });

  it("prefers the recorded configuration's parameters, context window included", () => {
    expect(
      runSamplingLabel(
        run({
          modelSampling: { temperature: 0.65, top_p: 0.95 },
          evaluationConfigurations: [
            {
              digest: "sha256:" + "b".repeat(64),
              modelProvider: "self-hosted",
              modelName: "unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF",
              modelQuantization: "UD-Q4_K_XL",
              modelParameters: { context_length: 128000, temperature: 0.65, top_p: 0.95 },
              harness: "claude-code",
              harnessVersion: "2.1.0",
              reasoningEffort: "provider_default",
              agentOptions: {},
              judge: { backend: "none", model: "", effort: "", modelQuantization: null },
            },
          ],
        }),
      ),
    ).toBe("context_length 128000 · temperature 0.65 · top_p 0.95");
  });
});

describe("runContinuationLabel", () => {
  it("labels continuation runs and names harnesses that could not continue", () => {
    expect(runContinuationLabel(run())).toBeNull();
    expect(
      runContinuationLabel(run({ continuation: { applied: ["codex"], unsupported: [] } })),
    ).toBe("continuation");
    expect(
      runContinuationLabel(
        run({ continuation: { applied: [], unsupported: ["opencode"] } }),
      ),
    ).toBe("continuation unsupported: opencode");
  });
});

describe("runSkillOverlayLabel", () => {
  it("names the uploaded skills a run injected, and nothing for the image's own", () => {
    expect(runSkillOverlayLabel(run())).toBeNull();
    expect(
      runSkillOverlayLabel(
        run({
          skillOverlay: {
            overlayId: "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110",
            label: null,
            folders: ["review-security"],
            manifestDigest: `sha256:${"d".repeat(64)}`,
          },
        }),
      ),
    ).toBe("prompts: review-security");
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

/** Renders under a query client, as every page holding the table does. */
function renderTable(table: ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const reread = vi.spyOn(client, "invalidateQueries");
  const view = render(<QueryClientProvider client={client}>{table}</QueryClientProvider>);
  return { client, reread, ...view };
}

/** Each case's run on the wire and the five cells the public site stores for it. */
const PUBLIC_LABELS: readonly { name: string; run: Record<string, unknown>; expected: Record<string, string> }[] = JSON.parse(
  readFileSync("../services/api/tests/fixtures/public_run_labels.json", "utf8"),
);

/** The public site stores these cells as text, so its Python port and this table share one fixture. */
describe("the cells the public site stores", () => {
  it.each(PUBLIC_LABELS.map((entry) => [entry.name, entry] as const))("%s", async (_name, { run: wire, expected }) => {
    const taskId = String(wire.task_id);
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ tasks: [{
      task_id: taskId, items: [wire], has_more: false, limit: 50, offset: 0,
      configurations: [], grade_counts: {}, scores_updating: false, scores_stale: false,
    }] })));
    const items = (await runsApi.fetchTaskRunBatch([taskId], 50))!.get(taskId)!.items;
    const table = renderTable(<CompletedRunsTable ariaLabel="Public labels" runs={items} showVersion groupRounds />);
    const headings = within(table.container).getAllByRole("columnheader").map((heading) => heading.textContent);
    const cells = within(table.container).getAllByRole("cell");
    /** The text a heading's cell opens with, leaving out its expandable breakdown. */
    const cell = (heading: string) => {
      const found = cells[headings.indexOf(heading)];
      return (found.querySelector("summary") ?? found).textContent;
    };
    expect({ model: cell("Model"), harness: cell("Harness"), reasoning: cell("Reasoning"), tokens: cell("Tokens"), cost: cell("Cost") }).toEqual(expected);
    vi.unstubAllGlobals();
  });
});

/** Recorded effort takes precedence when the launch configuration left it unresolved. */
it("prefers recorded effort over an unresolved configured default", () => {
  expect(runReasoningLabel(run({ reasoningEfforts: ["high"], evaluationConfigurations: [{ digest: "sha256:" + "a".repeat(64), modelProvider: "openrouter", modelName: "vendor/model", modelQuantization: null, harness: "codex", harnessVersion: "1.0.0", reasoningEffort: "provider_default", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } }] }))).toBe("high");
});

/** No Configuration column; continuation and prompt-overlay notes sit under the harness. */
it("shows no Configuration column and keeps run notes in the Harness cell", () => {
  const recorded = { digest: "sha256:" + "a".repeat(64), modelProvider: "openrouter", modelName: "vendor/model", modelQuantization: null, harness: "codex", harnessVersion: "1.0.0", reasoningEffort: "high", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const overlay = { overlayId: "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110", label: null, folders: ["review-security"], manifestDigest: `sha256:${"d".repeat(64)}` };
  renderTable(<CompletedRunsTable ariaLabel="Runs" runs={[
    run({ jobId: "recorded", evaluationConfigurations: [recorded] }),
    run({ jobId: "unresolved", evaluationConfigurationUnresolvedCount: 1 }),
    run({ jobId: "continued", continuation: { applied: ["codex"], unsupported: [] } }),
    run({ jobId: "overlaid", skillOverlay: overlay }),
  ]} />);
  const table = screen.getByRole("table", { name: "Runs" });
  expect(within(table).queryByRole("columnheader", { name: "Configuration" })).not.toBeInTheDocument();
  for (const text of ["Configuration recorded", "Configuration unavailable", "Not comparable"]) {
    expect(within(table).queryByText(text)).not.toBeInTheDocument();
  }
  const harnessColumn = within(table).getAllByRole("columnheader").findIndex((cell) => cell.textContent === "Harness");
  for (const note of ["continuation", "prompts: review-security"]) {
    const row = within(table).getByText(note).closest("tr")!;
    expect(row.querySelectorAll("td")[harnessColumn]).toContainElement(within(row).getByText(note));
  }
});

/** Unknown cost remains distinct from an explicitly measured free run. */
it("renders missing cost separately from measured zero", () => {
  renderTable(<CompletedRunsTable ariaLabel="Completed costs" runs={[
    run({ jobId: "missing-cost", model: "missing-cost-model", reasoningEfforts: ["high"], costUsd: null }),
    run({ jobId: "zero-cost", model: "zero-cost-model", reasoningEfforts: ["high"], costUsd: 0 }),
  ]} />);
  const missing = screen.getByText("missing-cost-model").closest("tr")!;
  const zero = screen.getByText("zero-cost-model").closest("tr")!;
  expect(within(missing).getByRole("cell", { name: "Not recorded" })).toBeInTheDocument();
  expect(within(zero).getByRole("cell", { name: "$0.00" })).toBeInTheDocument();
});

describe("run row menu", () => {
  const own = run({ jobId: "aaaabbbb-0000-4000-8000-000000000001" });
  const theirs = run({ jobId: "ccccdddd-0000-4000-8000-000000000002", submittedBy: "someone-else" });

  /** Opens the own run's menu and picks Delete run…. */
  async function openDelete(user: ReturnType<typeof userEvent.setup>) {
    await user.click(screen.getByRole("button", { name: "Actions for run aaaabbbb" }));
    await user.click(screen.getByRole("menuitem", { name: "Delete run…" }));
  }

  it("offers Delete run on the viewer's own run and nothing on another user's", () => {
    renderTable(<CompletedRunsTable ariaLabel="Runs" runs={[own, theirs]} />);
    expect(screen.getByRole("button", { name: "Actions for run aaaabbbb" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Actions for run ccccdddd" })).toBeNull();
  });

  /** Each job offers its menu on its first trial row; only the owned one can delete. */
  it("keeps real job menus on each job's first child and leaves grouped summaries clear", async () => {
    const config = { digest: "same", modelProvider: "openai", modelName: "gpt-6.1", modelQuantization: null, harness: "codex", harnessVersion: "1.0", reasoningEffort: "high", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
    const group = [own, theirs].map((member, index) => ({ ...member, taskId: "task", taskVersion: 1, evaluationConfigurations: [config], trialIds: index === 0 ? ["own-first", "own-second"] : ["other"] }));
    const preview = vi.spyOn(runsApi, "previewOwnerRunDeletion").mockResolvedValue({ preview_token: "tok", job_ids: [own.jobId], expires_at: "2099-01-01T00:00:00Z" });
    const user = userEvent.setup();
    renderTable(<CompletedRunsTable ariaLabel="Grouped deletions" runs={group} groupRounds />);
    expect(screen.queryByRole("button", { name: /Actions for run/ })).not.toBeInTheDocument();
    const toggle = screen.getByRole("button", { name: "3 trials" });
    await user.click(toggle);
    const children = screen.getByRole("table").querySelectorAll<HTMLElement>("[data-trial-row]");
    expect(within(children[0]).getByRole("button", { name: "Actions for run aaaabbbb" })).toBeInTheDocument();
    expect(within(children[1]).queryByRole("button", { name: /Actions for run/ })).not.toBeInTheDocument();
    // Another user's graded run of the task still opens its review, and nothing else.
    await user.click(within(children[2]).getByRole("button", { name: "Actions for run ccccdddd" }));
    expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual(["Review task outputs"]);
    await user.keyboard("{Escape}");
    expect(within(toggle.closest("tr")!).queryByRole("button", { name: /Actions for run/ })).not.toBeInTheDocument();
    await openDelete(user);
    expect(preview).toHaveBeenCalledWith([own.jobId]);
    expect(screen.getByText("Delete this run and its 2 trials?")).toBeInTheDocument();
  });

  it("previews the one run, confirms, deletes it and rereads the run lists", async () => {
    const preview = vi.spyOn(runsApi, "previewOwnerRunDeletion").mockResolvedValue({
      preview_token: "tok", job_ids: [own.jobId], expires_at: "2099-01-01T00:00:00Z",
    });
    const remove = vi.spyOn(runsApi, "deleteOwnerRuns").mockResolvedValue({
      purge_id: "p", deleted_job_ids: [own.jobId], failed_job_ids: [],
    });
    const user = userEvent.setup();
    const { reread } = renderTable(<CompletedRunsTable ariaLabel="Runs" runs={[own]} />);

    await openDelete(user);
    expect(preview).toHaveBeenCalledWith([own.jobId]);
    expect(screen.getByText("Delete this run and its 0 trials?")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Delete run" }));

    expect(remove).toHaveBeenCalledWith("tok");
    expect(reread).toHaveBeenCalledWith({ queryKey: ["runs"] });
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("forgets the deleted run's cached job, logs and trial reads", async () => {
    const withTrial = { ...own, trialIds: ["trial-own-1"] };
    vi.spyOn(runsApi, "previewOwnerRunDeletion").mockResolvedValue({
      preview_token: "tok", job_ids: [own.jobId], expires_at: "2099-01-01T00:00:00Z",
    });
    vi.spyOn(runsApi, "deleteOwnerRuns").mockResolvedValue({
      purge_id: "p", deleted_job_ids: [own.jobId], failed_job_ids: [],
    });
    const user = userEvent.setup();
    const { client } = renderTable(<CompletedRunsTable ariaLabel="Runs" runs={[withTrial]} />);
    client.setQueryData(["job", own.jobId, "dev-contributor"], { id: own.jobId, trialIds: ["trial-own-1"], liveTrialIds: [] });
    client.setQueryData(["job-logs", "dev-contributor", own.jobId], "log text");
    client.setQueryData(["trial", "trial-own-1", "dev-contributor"], { transcript: "purged" });
    client.setQueryData(["trial", "trial-other", "dev-contributor"], { transcript: "kept" });

    await openDelete(user);
    await user.click(screen.getByRole("button", { name: "Delete run" }));

    expect(client.getQueryData(["job", own.jobId, "dev-contributor"])).toBeUndefined();
    expect(client.getQueryData(["job-logs", "dev-contributor", own.jobId])).toBeUndefined();
    expect(client.getQueryData(["trial", "trial-own-1", "dev-contributor"])).toBeUndefined();
    expect(client.getQueryData(["trial", "trial-other", "dev-contributor"])).toEqual({ transcript: "kept" });
  });

  it("keeps the cached trial reads of a run the server failed to delete", async () => {
    const withTrial = { ...own, trialIds: ["trial-own-1"] };
    vi.spyOn(runsApi, "previewOwnerRunDeletion").mockResolvedValue({
      preview_token: "tok", job_ids: [own.jobId], expires_at: "2099-01-01T00:00:00Z",
    });
    vi.spyOn(runsApi, "deleteOwnerRuns").mockResolvedValue({
      purge_id: "p", deleted_job_ids: [], failed_job_ids: [own.jobId],
    });
    const user = userEvent.setup();
    const { client } = renderTable(<CompletedRunsTable ariaLabel="Runs" runs={[withTrial]} />);
    client.setQueryData(["trial", "trial-own-1", "dev-contributor"], { transcript: "still here" });

    await openDelete(user);
    await user.click(screen.getByRole("button", { name: "Delete run" }));

    expect(screen.getByRole("alert")).toHaveTextContent("failed to delete");
    expect(client.getQueryData(["trial", "trial-own-1", "dev-contributor"])).toEqual({ transcript: "still here" });
  });

  it("offers no Delete run to an owner who cannot write", () => {
    identityStore.setIdentity(identityStore.PRESETS.lab);
    try {
      renderTable(<CompletedRunsTable ariaLabel="Runs" runs={[{ ...own, submittedBy: "dev-lab" }]} />);
      expect(screen.queryByRole("button", { name: "Actions for run aaaabbbb" })).toBeNull();
    } finally {
      identityStore.setIdentity(identityStore.PRESETS.contributor);
    }
  });

  it("keeps the run when Keep is pressed", async () => {
    vi.spyOn(runsApi, "previewOwnerRunDeletion").mockResolvedValue({
      preview_token: "tok", job_ids: [own.jobId], expires_at: "2099-01-01T00:00:00Z",
    });
    const remove = vi.spyOn(runsApi, "deleteOwnerRuns");
    const user = userEvent.setup();
    renderTable(<CompletedRunsTable ariaLabel="Runs" runs={[own]} />);

    await openDelete(user);
    await user.click(screen.getByRole("button", { name: "Keep" }));
    expect(remove).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Actions for run aaaabbbb" })).toBeInTheDocument();
  });

  it("shows the server's refusal when the run cannot be deleted", async () => {
    vi.spyOn(runsApi, "previewOwnerRunDeletion").mockRejectedValue(
      new runsApi.RunRequestError("selected runs are not eligible for deletion", 409),
    );
    const remove = vi.spyOn(runsApi, "deleteOwnerRuns");
    const user = userEvent.setup();
    renderTable(<CompletedRunsTable ariaLabel="Runs" runs={[own]} />);

    await openDelete(user);
    expect(screen.getByRole("alert")).toHaveTextContent("selected runs are not eligible for deletion");
    expect(screen.queryByRole("button", { name: "Delete run" })).toBeNull();
    expect(remove).not.toHaveBeenCalled();
  });

  it("shows the server's reason and offers the menu again when the confirm is refused", async () => {
    vi.spyOn(runsApi, "previewOwnerRunDeletion").mockResolvedValue({
      preview_token: "tok", job_ids: [own.jobId], expires_at: "2099-01-01T00:00:00Z",
    });
    vi.spyOn(runsApi, "deleteOwnerRuns").mockRejectedValue(
      new runsApi.RunRequestError("deletion preview expired", 409),
    );
    const user = userEvent.setup();
    renderTable(<CompletedRunsTable ariaLabel="Runs" runs={[own]} />);

    await openDelete(user);
    await user.click(screen.getByRole("button", { name: "Delete run" }));
    expect(screen.getByRole("alert")).toHaveTextContent("deletion preview expired");
    expect(screen.queryByRole("button", { name: "Delete run" })).toBeNull();
    expect(screen.getByRole("button", { name: "Actions for run aaaabbbb" })).toBeEnabled();
  });

  it("reports a run the server failed to delete", async () => {
    vi.spyOn(runsApi, "previewOwnerRunDeletion").mockResolvedValue({
      preview_token: "tok", job_ids: [own.jobId], expires_at: "2099-01-01T00:00:00Z",
    });
    vi.spyOn(runsApi, "deleteOwnerRuns").mockResolvedValue({
      purge_id: "p", deleted_job_ids: [], failed_job_ids: [own.jobId],
    });
    const user = userEvent.setup();
    renderTable(<CompletedRunsTable ariaLabel="Runs" runs={[own]} />);

    await openDelete(user);
    await user.click(screen.getByRole("button", { name: "Delete run" }));
    expect(screen.getByRole("alert")).toHaveTextContent("failed to delete");
  });
});

/** Token totals use input plus output; cached input is already part of input. */
it.each([false, true])("renders token totals with partial coverage %s", (partial) => {
  const metrics = retainedMetricsSchema.parse({
    total_trajectories: 8, observed_trajectories: partial ? 6 : 8,
    known_prompt_tokens: 1000, prompt_tokens_covered_trajectories: partial ? 6 : 8,
    known_completion_tokens: 50, completion_tokens_covered_trajectories: partial ? 5 : 8,
    known_cached_tokens: 100, cached_tokens_covered_trajectories: 3,
  });
  renderTable(<CompletedRunsTable ariaLabel="Token totals" runs={[run({ retainedMetrics: metrics })]} />);
  expect(screen.getByRole("columnheader", { name: "Tokens" })).toBeInTheDocument();
  expect(screen.getByText(`1,050 total${partial ? " · partial" : ""}`)).toBeInTheDocument();
  const coverage = partial ? " · partial" : "";
  expect(screen.getByText(`Input: 1,000${coverage}`)).toBeInTheDocument();
  expect(screen.getByText(`Output: 50${partial ? " · partial" : ""}`)).toBeInTheDocument();
  expect(screen.getByText("Cached input: 100 · partial")).toBeInTheDocument();
});

/** The Tokens cell opens from the same arrow as the Model cell, not the browser's marker. */
it("opens the token breakdown from an arrow in place of the default marker", () => {
  const metrics = retainedMetricsSchema.parse({
    total_trajectories: 1, observed_trajectories: 1,
    known_prompt_tokens: 1000, prompt_tokens_covered_trajectories: 1,
    known_completion_tokens: 50, completion_tokens_covered_trajectories: 1,
  });
  renderTable(<CompletedRunsTable ariaLabel="Token arrow" runs={[run({ retainedMetrics: metrics })]} />);
  const summary = screen.getByText("1,050 total").closest("summary")!;
  expect(summary).toHaveClass("list-none");
  expect(summary.querySelectorAll("svg")).toHaveLength(2);
});

/** Unknown inventory prevents a complete total even when known counts match. */
it("keeps unknown sibling inventory and missing token categories visible", () => {
  const metrics = retainedMetricsSchema.parse({
    total_trajectories: 1, observed_trajectories: 1, missing_trajectory_inventory: true,
    known_prompt_tokens: 0, prompt_tokens_covered_trajectories: 1,
    known_completion_tokens: null, completion_tokens_covered_trajectories: 0,
  });
  renderTable(<CompletedRunsTable ariaLabel="Incomplete tokens" runs={[run({ retainedMetrics: metrics })]} />);
  expect(screen.getByText("Total not recorded")).toBeInTheDocument();
  expect(screen.getByText("Input: 0 · partial")).toBeInTheDocument();
  expect(screen.getByText("Output: —")).toBeInTheDocument();
  expect(screen.getByText("Cached input: —")).toBeInTheDocument();
});

/** Run elapsed includes orchestration; queue time is a separate preceding interval. */
it("labels elapsed and queue time and formats long runs in hours", () => {
  renderTable(<CompletedRunsTable ariaLabel="Run timing" runs={[run({
    submittedAt: "2026-10-12T21:03:00Z", startedAt: "2026-10-12T21:05:00Z",
    finishedAt: "2026-10-13T06:47:06Z",
  })]} />);
  expect(screen.getByRole("columnheader", { name: "Run elapsed" })).toBeInTheDocument();
  expect(screen.getByText("9:42:06")).toBeInTheDocument();
  expect(screen.getByText("Queued: 2:00")).toBeInTheDocument();
  expect(screen.getByTitle("Run start to completion, including setup, waits, and grading.")).toBeInTheDocument();
});

/** Invalid or reversed timestamps do not masquerade as a zero-duration run. */
it.each(["invalid", "2026-09-16T09:59:00Z"])("does not report elapsed time for %s", (finishedAt) => {
  renderTable(<CompletedRunsTable ariaLabel="Missing timing" runs={[run({ startedAt: "2026-09-16T10:00:00Z", finishedAt })]} />);
  expect(screen.getByLabelText("Run elapsed not recorded")).toHaveTextContent("—");
});


/** Past a day the hours keep counting, so a run never reads as shorter than it was. */
it("formats elapsed durations spanning days", () => {
  renderTable(<CompletedRunsTable ariaLabel="Long run timing" runs={[run({
    startedAt: "2026-10-12T21:05:00Z", finishedAt: "2026-10-14T06:47:06Z",
  })]} />);
  expect(screen.getByText("33:42:06")).toBeInTheDocument();
});

/** Separate jobs with identical recorded task/configuration share a disclosure row. */
it("aggregates matching jobs while keeping versions and unknown configurations apart", async () => {
  const user = userEvent.setup();
  const config = { digest: "same-config", modelProvider: "openai", modelName: "gpt-6-luna", modelQuantization: null, harness: "codex", harnessVersion: "0.162.1", reasoningEffort: "low", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const first = run({ taskId: "task", taskVersion: 4, jobId: "a", trialIds: ["t1"], trialRewards: { t1: 0 }, evaluationConfigurations: [config] });
  const members: Run[] = [
    first, { ...first, jobId: "b", trialIds: ["t2"], trialRewards: { t2: 0.5 } },
    { ...first, jobId: "c", taskVersion: 5 }, { ...first, jobId: "d", evaluationConfigurationUnresolvedCount: 1 },
    { ...first, jobId: "different-config", evaluationConfigurations: [{ ...config, digest: "other-config", reasoningEffort: "high" }] },
    { ...first, jobId: "e", modelSampling: { temperature: 0.7 } },
    { ...first, jobId: "f", trialIds: ["t3"], modelLoadSettings: { speculative_decoding: "auto", gpu_memory_mode: "balanced" }, modelParallelSlots: 8 },
  ];
  const { client, rerender } = renderTable(<CompletedRunsTable ariaLabel="Grouped runs" groupRounds runs={members} />);
  const table = screen.getByRole("table", { name: "Grouped runs" });
  // Job e differs only in recorded sampling, which the shared digest already covers.
  expect(within(table).getAllByRole("row")).toHaveLength(5);
  expect(within(table).getByText("3 rounds")).toBeInTheDocument();
  expect(within(table).getByText("0.50")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "3 trials" }));
  // Jobs a, b and f match; speed-only differences do not split f from the group.
  expect(table.querySelectorAll("[data-trial-row]")).toHaveLength(3);
  expect(within(table).queryAllByRole("table")).toHaveLength(0);
  rerender(<QueryClientProvider client={client}><CompletedRunsTable ariaLabel="Grouped runs" groupRounds runs={[{ ...first, jobId: "newer", trialIds: ["new-trial"] }, ...members]} /></QueryClientProvider>);
  expect(table.querySelectorAll("[data-trial-row]")).toHaveLength(4);
  expect(screen.getByRole("button", { name: "4 trials" })).toHaveAttribute("aria-expanded", "true");
});

/** A singleton can request older matching rounds before their page has loaded. */
it("offers all rounds for a paginated singleton and omits first-job aggregate tooltips", async () => {
  const user = userEvent.setup();
  const load = vi.fn();
  const config = { digest: "same", modelProvider: "openai", modelName: "gpt-6-luna", modelQuantization: null, harness: "codex", harnessVersion: "0.162.1", reasoningEffort: "low", agentOptions: { skill_overlay: "same-content" }, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const first = run({ taskId: "task", taskVersion: 1, jobId: "one", trialIds: ["one-trial"], costUsd: 1, modelParallelSlots: 8, skillOverlay: { overlayId: "upload-one", label: "first upload", folders: ["review"], manifestDigest: "same-content" }, evaluationConfigurations: [config] });
  const { client, rerender } = renderTable(<CompletedRunsTable ariaLabel="History" groupRounds totals={totals("task", "same", { trialCount: 3 })} onShowAllRounds={load} runs={[first]} />);
  await user.click(screen.getByRole("button", { name: "3 trials" }));
  expect(load).toHaveBeenCalledOnce();
  rerender(<QueryClientProvider client={client}><CompletedRunsTable ariaLabel="History" groupRounds runs={[first, { ...first, jobId: "two", trialIds: ["two-trial"], costUsd: 2, skillOverlay: { ...first.skillOverlay!, overlayId: "upload-two", label: "second upload" } }, { ...first, jobId: "different-skills", evaluationConfigurations: [{ ...config, digest: "different-skill-config", agentOptions: { skill_overlay: "different-content" } }], trialIds: ["different-skill-trial"], costUsd: 4, skillOverlay: { ...first.skillOverlay!, manifestDigest: "different-content" } }, { ...first, jobId: "non-owned", trialIds: ["non-owned-trial"], costUsd: 3, skillOverlay: undefined }]} totals={totals("task", "same", { trialCount: 3 })} /></QueryClientProvider>);
  expect(screen.getAllByRole("table")).toHaveLength(1);
  expect(screen.getByRole("table").querySelectorAll("[data-trial-row]")).toHaveLength(3);
  expect(screen.queryByText("$6.00")).not.toBeInTheDocument();
  const aggregate = screen.getByText("3 rounds").closest("tr")!;
  expect(within(aggregate).queryByText(/lanes 8/)).not.toBeInTheDocument();
  expect(within(aggregate).queryByText(/first upload/)).not.toBeInTheDocument();
  expect(screen.getByText("3 rounds")).not.toHaveAttribute("title");
  expect(screen.getByText("3 rounds")).not.toHaveAttribute("aria-label");
});

/** The first four visible group rows fill before the rest of a longer table is read. */
it("reads the first four group rows before offscreen groups", async () => {
  const configuration = { digest: "same", modelProvider: "openai", modelName: "gpt-6.1", modelQuantization: null, harness: "codex", harnessVersion: "1.0", reasoningEffort: "high", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const ids = Array.from({ length: 8 }, (_, index) => `best-${index}`);
  const runs = ids.map((id, index) => run({
    jobId: `job-${index}`, taskId: `task-${index}`, taskVersion: 1,
    evaluationConfigurations: [{ ...configuration, digest: `digest-${index}` }],
    trialIds: [id], trialRewards: { [id]: 1 }, trialSummariesDeferred: true,
  }));
  type Summary = NonNullable<Run["trialSummaries"]>[string];
  const pending: { resolve: (value: Record<string, Summary>) => void; reject: (error: Error) => void }[] = [];
  const load = vi.spyOn(runsApi, "fetchRunTrialSummaries").mockImplementation(() => new Promise((resolve, reject) => pending.push({ resolve, reject })));
  renderTable(<CompletedRunsTable ariaLabel="Visible summaries" runs={runs} groupRounds />);
  await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
  expect(load.mock.calls[0][0]).toEqual(ids.slice(0, 4));
  const summary = (index: number): Summary => ({
    started_at: null, finished_at: null, agent: "codex", agent_version: null, model: null,
    reasoning_efforts: [], retained_metrics: null, n_input_tokens: 10, n_output_tokens: 5, cost_usd: index + 1,
  });
  await act(async () => pending[0].resolve(Object.fromEntries(ids.slice(0, 4).map((id, index) => [id, summary(index)]))));
  await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
  expect(load.mock.calls[1][0]).toEqual(ids.slice(4));
  const rows = screen.getByRole("table", { name: "Visible summaries" }).querySelectorAll<HTMLElement>("tbody tr");
  for (const [index, row] of [...rows].slice(0, 4).entries()) {
    expect(within(row).getByText(`$${index + 1}.00`)).toBeInTheDocument();
  }
  expect(screen.getAllByText("Loading usage…")).toHaveLength(8);
  await act(async () => pending[1].resolve(Object.fromEntries(ids.slice(4).map((id, index) => [id, summary(index + 4)]))));
  await waitFor(() => expect(screen.queryByText("Loading usage…")).not.toBeInTheDocument());
  for (const [index, row] of [...rows].slice(4).entries()) {
    expect(within(row).getByText(`$${index + 5}.00`)).toBeInTheDocument();
  }
});

/** The best trial loads while collapsed; expansion requests the other trials. */
it("loads the best trial before expansion and keeps pending states explicit", async () => {
  const user = userEvent.setup();
  const resolve: ((value: Record<string, NonNullable<Run["trialSummaries"]>[string]>) => void)[] = [];
  const load = vi.spyOn(runsApi, "fetchRunTrialSummaries").mockImplementation(() => new Promise((done) => { resolve.push(done); }));
  renderTable(<CompletedRunsTable ariaLabel="Deferred" runs={[run({
    trialIds: ["first", "second", "third"], trialSummariesDeferred: true,
    trialRewards: { first: 0 },
  })]} />);
  await waitFor(() => expect(load).toHaveBeenCalledWith(["first"], expect.any(AbortSignal)));
  expect(screen.getAllByText("Loading usage…")).toHaveLength(2);
  const toggle = screen.getByRole("button", { name: "3 trials" });
  await user.click(toggle);
  expect(screen.getAllByText("Loading trial details…").length).toBeGreaterThan(0);
  expect(screen.queryByText("Trial details unavailable")).not.toBeInTheDocument();
  resolve[0]({ first: { started_at: null, finished_at: null, agent: "codex", agent_version: null, model: null, reasoning_efforts: [], retained_metrics: null, cost_usd: null } });
  await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
  expect(load).toHaveBeenNthCalledWith(2, ["first", "second", "third"], expect.any(AbortSignal));
  resolve[1]({ first: { started_at: null, finished_at: null, agent: "codex", agent_version: null, model: null, reasoning_efforts: [], retained_metrics: null, cost_usd: null } });
  expect(await screen.findByRole("link", { name: "View trial 1" })).toHaveAttribute("href", "/trials/first");
  expect(screen.getAllByText("Trial details unavailable")).toHaveLength(2);
  expect(screen.getByRole("button", { name: "3 trials" })).toHaveAttribute("aria-expanded", "true");
});


/** Every collapsed best ID stays ahead of expansion-only IDs across table groups. */
it("queues every best trial before expansion-only chunks", async () => {
  const user = userEvent.setup();
  const configuration = { digest: "same", modelProvider: "openai", modelName: "gpt-6.1", modelQuantization: null, harness: "codex", harnessVersion: "1.0", reasoningEffort: "high", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const expandedIds = Array.from({ length: 150 }, (_, index) => `expanded-${index}`);
  const expandedRewards = Object.fromEntries(expandedIds.map((id, index) => [id, index === expandedIds.length - 1 ? 1 : 0]));
  const runs = [
    run({ jobId: "expanded", taskId: "expanded-task", taskVersion: 1, evaluationConfigurations: [configuration], trialIds: expandedIds, trialRewards: expandedRewards, trialSummariesDeferred: true }),
    run({ jobId: "collapsed", taskId: "collapsed-task", taskVersion: 1, evaluationConfigurations: [configuration], trialIds: ["collapsed-best"], trialRewards: { "collapsed-best": 1 }, trialSummariesDeferred: true }),
  ];
  const summary = { started_at: null, finished_at: null, agent: "codex", agent_version: null, model: null, reasoning_efforts: [], retained_metrics: null, cost_usd: null };
  const load = vi.spyOn(runsApi, "fetchRunTrialSummaries")
    .mockRejectedValueOnce(new Error("Temporary failure"))
    .mockImplementation(async (ids) => Object.fromEntries(ids.map((id) => [id, summary])));
  renderTable(<CompletedRunsTable ariaLabel="Prioritized summaries" runs={runs} groupRounds />);
  await screen.findByRole("alert");
  await user.click(screen.getByRole("button", { name: "150 trials" }));
  await screen.findByRole("link", { name: "View trial 150" });
  expect(load.mock.calls[1][0].slice(0, 2)).toEqual(["expanded-149", "collapsed-best"]);
});

/** The rendered retry control recovers failed detail reads without losing trial rows. */
it("recovers deferred rows through the Retry trial details button", async () => {
  const user = userEvent.setup();
  const trialIds = ["first", "second", "third"];
  const evidence = { started_at: null, finished_at: null, agent: "codex", agent_version: null, model: null, reasoning_efforts: [], retained_metrics: null, cost_usd: null };
  const load = vi.spyOn(runsApi, "fetchRunTrialSummaries")
    .mockRejectedValue(new Error("Temporary failure"));
  renderTable(<CompletedRunsTable ariaLabel="Retry details" runs={[run({
    trialIds, trialSummariesDeferred: true, trialRewards: { first: 0 },
  })]} />);
  const toggle = screen.getByRole("button", { name: "3 trials" });
  await user.click(toggle);
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Trial details could not be loaded.");
  expect(screen.getAllByText("Trial details not loaded")).toHaveLength(3);
  expect(screen.queryByText("Trial details unavailable")).not.toBeInTheDocument();
  expect(screen.queryByRole("link", { name: /View trial/ })).not.toBeInTheDocument();
  expect(load).toHaveBeenCalledTimes(2);
  load.mockResolvedValue(Object.fromEntries(trialIds.map((id) => [id, evidence])));
  await user.click(within(alert).getByRole("button", { name: "Retry trial details" }));
  expect(await screen.findByRole("link", { name: "View trial 3" })).toHaveAttribute("href", "/trials/third");
  expect(screen.getAllByRole("link", { name: /View trial/ })).toHaveLength(3);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.queryByText("Trial details not loaded")).not.toBeInTheDocument();
  expect(screen.getByRole("table").querySelectorAll("[data-trial-row]")).toHaveLength(3);
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  expect(load).toHaveBeenCalledTimes(3);
  expect(load).toHaveBeenLastCalledWith(trialIds, expect.any(AbortSignal));
});

/** Unavailable summaries retain inventory without claiming readable individual evidence. */
it.each([false, true])("labels unavailable trial details without leaking individual evidence (older API %s)", async (olderApi) => {
  const user = userEvent.setup();
  const evidence = { started_at: null, finished_at: null, agent: "codex", agent_version: null, model: null, reasoning_efforts: [], retained_metrics: null, cost_usd: null };
  renderTable(<CompletedRunsTable ariaLabel="Unavailable trial" runs={[run({
    trialIds: ["readable", "unavailable"], trialRewards: { readable: 0, unavailable: 0.99 },
    trialSummaries: olderApi ? undefined : { readable: evidence }, reward: 0.99,
    costUsd: 42, inputTokens: 900, outputTokens: 100,
  })]} />);
  const toggle = screen.getByRole("button", { name: "2 trials" });
  await user.click(toggle);
  const table = screen.getByRole("table", { name: "Unavailable trial" });
  const missing = table.querySelector<HTMLElement>('[data-trial-row="unavailable"]')!;
  expect(table.querySelectorAll("[data-trial-row]")).toHaveLength(2);
  expect(toggle).toHaveTextContent("2");
  expect(within(missing).getByText("Trial details unavailable")).toBeInTheDocument();
  expect(within(missing).queryByRole("link", { name: /View trial/ })).not.toBeInTheDocument();
  expect(within(missing).queryByText("0.99")).not.toBeInTheDocument();
  expect(within(missing).queryByText("$42.00")).not.toBeInTheDocument();
  expect(within(missing).queryByText("1,000 total")).not.toBeInTheDocument();
  if (!olderApi) {
    const readable = table.querySelector<HTMLElement>('[data-trial-row="readable"]')!;
    expect(within(readable).getByRole("link", { name: "View trial 1" })).toBeInTheDocument();
    expect(within(readable).getByText("0.00")).toBeInTheDocument();
    expect(within(readable).queryByText("Trial details unavailable")).not.toBeInTheDocument();
  }
});

/** Five retained trials use the parent table's columns and native keyboard disclosure. */
it("expands five trials as sibling rows under one header without copying job totals", async () => {
  const user = userEvent.setup();
  const trialIds = Array.from({ length: 5 }, (_, index) => `trial-${index}`);
  const summary = { started_at: null, finished_at: null, agent: "codex", agent_version: null, model: null, reasoning_efforts: [], retained_metrics: null, cost_usd: null };
  renderTable(<CompletedRunsTable ariaLabel="Five trials" runs={[run({ trialIds, trialSummaries: Object.fromEntries(trialIds.map((id) => [id, summary])), trialRewards: { "trial-0": 0, "trial-1": 0.75 }, costUsd: 42 })]} />);
  const toggle = screen.getByRole("button", { name: "5 trials" });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("link", { name: "View trial 1" })).not.toBeInTheDocument();
  toggle.focus();
  await user.keyboard("{Enter}");
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  expect(toggle).toHaveTextContent("5");
  expect(screen.getAllByRole("table")).toHaveLength(1);
  const table = screen.getByRole("table", { name: "Five trials" });
  const rows = within(table).getAllByRole("row");
  expect(rows).toHaveLength(7);
  const columns = within(table).getAllByRole("columnheader").length;
  for (const child of rows.slice(2)) {
    expect(Array.from((child as HTMLTableRowElement).cells).reduce((width, cell) => width + cell.colSpan, 0)).toBe(columns);
    expect(child).toHaveAttribute("data-trial-row");
    expect(within(child).queryByText("$42.00")).not.toBeInTheDocument();
  }
  expect(within(rows[2]).getByText("0.00")).toBeInTheDocument();
  expect(within(rows[4]).queryByText("0.00")).not.toBeInTheDocument();
  expect(within(rows[6]).getByRole("link", { name: "View trial 5" })).toHaveAttribute("href", "/trials/trial-4");
  await user.keyboard(" ");
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(screen.getAllByRole("row")).toHaveLength(2);
});


it.each([false, true])("keeps summary and trial rows white under a bold gray header (scrolling %s)", async (scrollContained) => {
  const user = userEvent.setup();
  renderTable(<CompletedRunsTable ariaLabel="Two trials" scrollContained={scrollContained} runs={[run({ trialIds: ["one", "two"], trialSummaries: {} })]} />);
  await user.click(screen.getByRole("button", { name: "2 trials" }));
  const table = screen.getByRole("table", { name: "Two trials" });
  expect(table).toHaveClass("bg-panel");
  expect(table.querySelector("thead")).toHaveClass("bg-elev");
  expect(table.querySelector("thead")!.classList.contains("sticky")).toBe(scrollContained);
  for (const heading of within(table).getAllByRole("columnheader")) expect(heading).toHaveClass("font-sans", "font-bold", "text-text");
  const rows = within(table).getAllByRole("row").slice(1);
  expect(rows).toHaveLength(3);
  for (const row of rows) expect(row.className).not.toMatch(/\bbg-/);
  expect(table.querySelector("[data-trial-row] > td")).toHaveClass("border-l-2", "pl-6");
});

/** The best trial supplies parent usage and each child keeps its own evidence. */
it("selects best grouped usage and expands mixed groups independently", async () => {
  const user = userEvent.setup();
  const configuration = { digest: "same", modelProvider: "openai", modelName: "gpt-6.1", modelQuantization: null, harness: "codex", harnessVersion: "1.0", reasoningEffort: "high", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const metrics = retainedMetricsSchema.parse({ total_trajectories: 1, observed_trajectories: 1,
    known_prompt_tokens: 100, prompt_tokens_covered_trajectories: 1,
    known_completion_tokens: 20, completion_tokens_covered_trajectories: 1,
    known_cached_tokens: 50, cached_tokens_covered_trajectories: 1, known_cost_usd: 0.25, cost_usd_covered_trajectories: 1 });
  const evidence = { started_at: "2026-09-16T10:00:00Z", finished_at: "2026-09-16T10:00:12Z", agent: "codex", agent_version: "1.0", model: "openai/gpt-6.1", reasoning_efforts: ["high"], retained_metrics: metrics, cost_usd: 0.25 };
  const first = run({ jobId: "a", taskId: "task", taskVersion: 1, evaluationConfigurations: [configuration], trialIds: ["a"], trialRewards: { a: 0 }, retainedMetrics: metrics, costUsd: 0.25, trialSummaries: { a: evidence } });
  const members = [first, { ...first, jobId: "b", trialIds: ["b", "c"], trialRewards: { b: null, c: 1 }, trialSummaries: { b: { ...evidence, cost_usd: null, retained_metrics: null }, c: evidence }, costUsd: 0.5 },
    { ...first, jobId: "d", trialIds: ["d"], retainedMetrics: null, costUsd: null },
    { ...first, jobId: "other", taskVersion: 2, trialIds: ["e", "f"], trialSummaries: {} }];
  renderTable(<CompletedRunsTable ariaLabel="Mixed" runs={members} groupRounds showTask showVersion />);
  const summary = screen.getByRole("button", { name: "4 trials" }).closest("tr")!;
  expect(within(summary).getByText("120 total")).toBeInTheDocument();
  expect(within(summary).getByText("$0.25")).toBeInTheDocument();
  expect(screen.queryByText("See rounds")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "4 trials" }));
  expect(screen.getByRole("button", { name: "2 trials" })).toHaveAttribute("aria-expanded", "false");
  const children = screen.getByRole("table").querySelectorAll("[data-trial-row]");
  expect(children).toHaveLength(4);
  expect(within(children[0] as HTMLElement).getByText("120 total")).toBeInTheDocument();
  expect(within(children[0] as HTMLElement).getByText("12.0s")).toBeInTheDocument();
  expect(within(children[0] as HTMLElement).getByText("gpt-6.1")).toBeInTheDocument();
  expect(within(children[0] as HTMLElement).getByText("codex 1.0")).toBeInTheDocument();
  expect(within(children[0] as HTMLElement).getByText("high")).toBeInTheDocument();
  expect(within(children[0] as HTMLElement).getByText("0.00")).toBeInTheDocument();
  expect(within(children[0] as HTMLElement).queryByText("Configuration recorded")).not.toBeInTheDocument();
  expect(within(children[1] as HTMLElement).getByLabelText("Token usage not recorded")).toBeInTheDocument();
  expect(within(children[1] as HTMLElement).queryByText("1.00")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "2 trials" }));
  expect(screen.getByRole("table").querySelectorAll("[data-trial-row]")).toHaveLength(6);
  await user.click(screen.getByRole("button", { name: "4 trials" }));
  expect(screen.getByRole("table").querySelectorAll("[data-trial-row]")).toHaveLength(2);
  expect(screen.getByRole("button", { name: "4 trials" })).toHaveAttribute("aria-expanded", "false");
});


/** Promoted trial totals predate retained trajectory inventory and still name real usage. */
it("shows historical trial counters without borrowing aggregate usage", async () => {
  const user = userEvent.setup();
  const summary = { started_at: null, finished_at: null, agent: "codex", agent_version: null, model: null, reasoning_efforts: [], retained_metrics: null, cost_usd: null, n_input_tokens: 100, n_cache_tokens: 30, n_output_tokens: 20 };
  renderTable(<CompletedRunsTable ariaLabel="Historical" runs={[run({ trialIds: ["known", "missing"], trialSummaries: { known: summary } })]} />);
  await user.click(screen.getByRole("button", { name: "2 trials" }));
  const known = screen.getByRole("link", { name: "View trial 1" }).closest("tr")!;
  expect(within(known).getByText("120 total")).toBeInTheDocument();
  expect(within(known).getByText("Cached input: 30")).toBeInTheDocument();
  expect(within(known).queryByText(/trajectories/)).not.toBeInTheDocument();
  const missing = screen.getByRole("table").querySelector<HTMLElement>('[data-trial-row="missing"]')!;
  expect(within(missing).getByLabelText("Token usage not recorded")).toBeInTheDocument();
  expect(within(missing).getByText("Trial details unavailable")).toBeInTheDocument();
});


/** Missing trial usage must not borrow historical job counters. */
it("does not allocate historical job counters to the best trial", async () => {
  const user = userEvent.setup();
  const config = { digest: "same", modelProvider: "openai", modelName: "gpt-6.1", modelQuantization: null, harness: "codex", harnessVersion: "1.0", reasoningEffort: "high", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const first = run({ taskId: "task", taskVersion: 1, evaluationConfigurations: [config], trialIds: ["one"], inputTokens: 100, cachedTokens: 30, outputTokens: 20 });
  renderTable(<CompletedRunsTable ariaLabel="Old totals" groupRounds runs={[first,
    { ...first, jobId: "two", trialIds: ["two"], inputTokens: 200, cachedTokens: 60, outputTokens: 40 },
    { ...first, jobId: "three", trialIds: ["three"], inputTokens: null, cachedTokens: null, outputTokens: null }]} />);
  expect(screen.getByLabelText("Token usage not recorded")).toBeInTheDocument();
  expect(screen.queryByText("360 total · partial")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "3 trials" }));
  for (const child of screen.getByRole("table").querySelectorAll<HTMLElement>("[data-trial-row]")) expect(within(child).getByLabelText("Token usage not recorded")).toBeInTheDocument();
});

/** Mixed aggregate storage does not supply missing trial evidence. */
it("does not substitute mixed aggregate metrics for best-trial usage", () => {
  const config = { digest: "same", modelProvider: "openai", modelName: "gpt-6.1", modelQuantization: null, harness: "codex", harnessVersion: "1.0", reasoningEffort: "high", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const metrics = retainedMetricsSchema.parse({ total_trajectories: 2, observed_trajectories: 1,
    known_prompt_tokens: 1000, prompt_tokens_covered_trajectories: 1,
    known_completion_tokens: 20, completion_tokens_covered_trajectories: 1,
    known_cached_tokens: 100, cached_tokens_covered_trajectories: 1 });
  const modern = run({ taskId: "task", taskVersion: 1, evaluationConfigurations: [config], trialIds: ["modern"], retainedMetrics: metrics, inputTokens: 1000, outputTokens: 20, cachedTokens: 100, costUsd: 2.5 });
  renderTable(<CompletedRunsTable ariaLabel="Mixed token storage" groupRounds runs={[modern,
    { ...modern, jobId: "legacy", trialIds: ["legacy"], retainedMetrics: null, inputTokens: 200, cachedTokens: 60, outputTokens: 40, costUsd: 1.25 },
    { ...modern, jobId: "missing", trialIds: ["missing"], retainedMetrics: null, inputTokens: null, cachedTokens: null, outputTokens: null }]} />);
  expect(screen.getByLabelText("Token usage not recorded")).toBeInTheDocument();
  expect(screen.getByTitle("Not recorded")).toBeInTheDocument();
  expect(screen.queryByText("$2.50")).not.toBeInTheDocument();
  expect(screen.queryByText("1,260 total · partial")).not.toBeInTheDocument();
});

/** Trial effort labels use the same frozen-default vocabulary as their summary. */
it("formats a trial's provider default through its owning run", async () => {
  const user = userEvent.setup();
  const evidence = { started_at: null, finished_at: null, agent: "opencode", agent_version: null, model: null, reasoning_efforts: ["provider_default"], retained_metrics: null, cost_usd: null };
  renderTable(<CompletedRunsTable ariaLabel="Trial reasoning" runs={[run({ trialIds: ["a", "b"], modelReasoning: { supports: true, defaultEffort: "high" }, trialSummaries: { a: evidence } })]} />);
  await user.click(screen.getByRole("button", { name: "2 trials" }));
  const child = screen.getByRole("link", { name: "View trial 1" }).closest("tr")!;
  expect(within(child).getByText("model default: high")).toBeInTheDocument();
  expect(within(child).queryByText("provider_default")).not.toBeInTheDocument();
});

/** A singleton remains directly accessible and collapsible after older history finishes. */
it("keeps a paginated singleton link and its expanded toggle when history ends", async () => {
  const user = userEvent.setup();
  const config = { digest: "same", modelProvider: "openai", modelName: "gpt-6.1", modelQuantization: null, harness: "codex", harnessVersion: "1.0", reasoningEffort: "high", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const evidence = { started_at: null, finished_at: null, agent: "codex", agent_version: null, model: null, reasoning_efforts: [], retained_metrics: null, cost_usd: null };
  const singleton = run({ taskId: "task", taskVersion: 1, evaluationConfigurations: [config], trialIds: ["only"], trialSummaries: { only: evidence } });
  const { client, rerender } = renderTable(<CompletedRunsTable ariaLabel="Singleton" runs={[singleton]} groupRounds totals={totals("task", "same", { trialCount: 2 })} />);
  expect(screen.getByRole("link", { name: "View run" })).toHaveAttribute("href", "/trials/only");
  await user.click(screen.getByRole("button", { name: "2 trials" }));
  rerender(<QueryClientProvider client={client}><CompletedRunsTable ariaLabel="Singleton" runs={[singleton]} groupRounds totals={totals("task", "same")} /></QueryClientProvider>);
  expect(screen.getByRole("link", { name: "View trial 1" })).toBeInTheDocument();
  const toggle = screen.getByRole("button", { name: "1 trial" });
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  await user.click(toggle);
  expect(screen.queryByRole("link", { name: "View trial 1" })).not.toBeInTheDocument();
});

/** Best usage follows score and stable ties across a run's unique trials. */
it("pairs the best grade with trial usage", async () => {
  const evidence = { started_at: null, finished_at: null, agent: "codex", agent_version: null, model: null, reasoning_efforts: [], retained_metrics: null, cost_usd: 0.37, n_input_tokens: 23_000_000, n_output_tokens: 214_121, n_cache_tokens: 20_000_000 };
  const bestRun = run({
    trialIds: ["low", "best", "middle", "best", "ungraded"], trialRewards: { low: 0, best: 1, middle: 0.8, ungraded: null },
    trialSummaries: { best: evidence }, inputTokens: 60_999_179, outputTokens: 476_909, costUsd: 1.07,
  });
  renderTable(<CompletedRunsTable ariaLabel="Best metrics" runs={[bestRun]} />);
  expect(screen.queryByText("Best trial")).not.toBeInTheDocument();
  expect(screen.getByText("23,214,121 total")).toBeInTheDocument();
  expect(screen.getByText("Cached input: 20,000,000")).toBeInTheDocument();
  expect(screen.getByText("$0.37")).toBeInTheDocument();
  expect(screen.queryByText("61,476,088 total")).not.toBeInTheDocument();
  // A run without a server total shows no pass rates: those are the server's.
  expect(screen.queryByRole("columnheader", { name: /^pass@/ })).not.toBeInTheDocument();
  await userEvent.setup().click(screen.getByRole("button", { name: "4 trials" }));
  const rows = screen.getAllByRole("row");
  const columnCount = within(rows[0]).getAllByRole("columnheader").length;
  for (const row of rows.slice(1)) {
    expect(Array.from((row as HTMLTableRowElement).cells).reduce((width, cell) => width + cell.colSpan, 0)).toBe(columnCount);
  }
});


/** Fractional ties use trial IDs, including when the highest score is below full marks. */
it("breaks equal-score ties by trial ID and reports fractional grades as non-passes", () => {
  const evidence = { started_at: null, finished_at: null, agent: "codex", agent_version: null, model: null, reasoning_efforts: [], retained_metrics: null, cost_usd: 0.2, n_input_tokens: 100, n_output_tokens: 20 };
  renderTable(<CompletedRunsTable ariaLabel="Ties" runs={[run({
    reward: 0.8, trialIds: ["z", "a", "b"], trialRewards: { z: 0.8, a: 0.8, b: 0.2 },
    trialSummaries: { a: evidence, z: { ...evidence, n_input_tokens: 900, cost_usd: 3 } },
  })]} />);
  expect(screen.getByText("120 total")).toBeInTheDocument();
  expect(screen.getByText("$0.20")).toBeInTheDocument();
});

/** The server totals every run of a configuration, not just the rows loaded. */
it("renders a configuration's server totals beyond its loaded runs", async () => {
  const config = { digest: "same", modelProvider: "openai", modelName: "gpt-6-luna", modelQuantization: null, harness: "codex", harnessVersion: "0.162.1", reasoningEffort: "max", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const loaded = run({ taskId: "ge-d02", taskVersion: 1, jobId: "page-one", trialIds: ["t1"], trialRewards: { t1: 0 }, evaluationConfigurations: [config] });
  const load = vi.spyOn(runsApi, "fetchRunTrialSummaries").mockResolvedValue({});
  renderTable(<CompletedRunsTable ariaLabel="Luna max" groupRounds runs={[loaded]} totals={totals("ge-d02", "same", {
    trialCount: 5, gradedCount: 5, successCount: 2, bestReward: 1, bestTrialId: "unloaded-best",
    passAtK: { "1": 0.4, "2": 0.7, "4": 1, "5": 1 },
  })} />);
  const table = screen.getByRole("table", { name: "Luna max" });
  expect(within(table).getByText("5 rounds")).toBeInTheDocument();
  expect(within(table).getByRole("button", { name: "5 trials" })).toBeInTheDocument();
  expect(within(table).getByText("1.00")).toBeInTheDocument();
  expect(within(table).queryByText(/partial history|loaded rounds/)).not.toBeInTheDocument();
  const headers = within(table).getAllByRole("columnheader").filter((header) => header.textContent?.startsWith("pass@"));
  expect(headers.map((header) => header.textContent)).toEqual(["pass@1", "pass@2", "pass@4", "pass@5"]);
  expect(within(table).getByText("40.00%")).toBeInTheDocument();
  expect(within(table).getByText("70.00%")).toBeInTheDocument();
  // The best trial sits on a run not loaded yet, so its usage is read by id.
  await waitFor(() => expect(load).toHaveBeenCalledWith(["unloaded-best"], expect.any(AbortSignal)));
});

/** A long ladder pages ten pass columns at a time. */
it("pages a long pass@k ladder", async () => {
  const user = userEvent.setup();
  const config = { digest: "same", modelProvider: "openai", modelName: "gpt-6.1", modelQuantization: null, harness: "codex", harnessVersion: "1.0", reasoningEffort: "high", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const ladder = [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 2001];
  renderTable(<CompletedRunsTable ariaLabel="Ladder" groupRounds runs={[run({ taskId: "task", taskVersion: 1, trialIds: ["t"], evaluationConfigurations: [config] })]}
    totals={totals("task", "same", { trialCount: 2001, passAtK: Object.fromEntries(ladder.map((k) => [String(k), 1])) })} />);
  const passHeaders = () => screen.getAllByRole("columnheader").filter((header) => header.textContent?.startsWith("pass@")).map((header) => header.textContent);
  expect(passHeaders()).toEqual(ladder.slice(0, 10).map((k) => `pass@${k}`));
  await user.click(screen.getByRole("button", { name: "Next pass rates" }));
  expect(passHeaders()).toEqual(["pass@1024", "pass@2001"]);
  expect(screen.getByRole("button", { name: "Next pass rates" })).toBeDisabled();
});

/** A regraded run shows how many grades it has beside the one that counts. */
it("shows a regraded run's grade count", () => {
  renderTable(<CompletedRunsTable ariaLabel="Regraded" runs={[run({ trialIds: ["graded-twice"], trialRewards: { "graded-twice": 0.9 }, reward: 0.9 })]}
    gradeCounts={{ "graded-twice": 2 }} />);
  expect(screen.getByText("0.90")).toBeInTheDocument();
  expect(screen.getByText("· 2 grades")).toBeInTheDocument();
});


/** A best trial whose run has its summaries loaded, and none for that trial, is not recorded. */
it("does not wait on usage a loaded run never recorded", () => {
  renderTable(<CompletedRunsTable ariaLabel="No summary" runs={[run({ trialIds: ["best"], trialRewards: { best: 1 }, trialSummaries: {} })]} />);
  expect(screen.queryByText("Loading usage…")).not.toBeInTheDocument();
  expect(screen.getByLabelText("Token usage not recorded")).toBeInTheDocument();
});

/** Rows group on the configuration identity the server totals, so one total backs one row. */
it("groups runs the server totals as one configuration into one row", () => {
  const config = { digest: "same", modelProvider: "openai", modelName: "gpt-6.1", modelQuantization: null, harness: "codex", harnessVersion: "1.0", reasoningEffort: "high", agentOptions: { continue_until_budget: true }, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const first = run({ taskId: "task", taskVersion: 1, jobId: "a", trialIds: ["a1"], trialRewards: { a1: 1 }, evaluationConfigurations: [config], continuation: { applied: ["codex"], unsupported: [] } });
  renderTable(<CompletedRunsTable ariaLabel="One configuration" groupRounds totals={totals("task", "same", { trialCount: 2 })} runs={[first,
    { ...first, jobId: "b", trialIds: ["b1"], continuation: { applied: [], unsupported: ["codex"] } }]} />);
  expect(within(screen.getByRole("table", { name: "One configuration" })).getAllByRole("row")).toHaveLength(2);
  expect(screen.getByText("2 rounds")).toBeInTheDocument();
});

it("links a run's task to the one task page", () => {
  renderTable(<CompletedRunsTable ariaLabel="With task" runs={[run({ taskId: "task-1", taskName: "task-one" })]} showTask />);
  expect(screen.getByRole("link", { name: "task-one" })).toHaveAttribute("href", "/tasks/task-1");
});

it("reads a personal org in the Task column as the person, with the raw org/name on hover", async () => {
  vi.spyOn(namesApi, "fetchPersonNames").mockImplementation(answerNames(new Map([["dev-contributor", { name: "Dev Contributor", role: "contributor" }]])));
  renderTable(<CompletedRunsTable ariaLabel="Mine" runs={[run({ taskId: "task-1", taskName: "q3-ledger-reconcile-1-fork", org: "dev-contributor" })]} showTask />);

  const link = await screen.findByRole("link", { name: "Dev Contributor/q3-ledger-reconcile-1-fork" });
  expect(link).toHaveAttribute("title", "dev-contributor/q3-ledger-reconcile-1-fork");
  expect(link).toHaveAttribute("href", "/tasks/task-1");
});

/** Production's editorial-skills round: dev-admin's one vote went to grok-4.7. */
const PICK = { trial_id: "be08699e-0000-4000-8000-000000000001", agent: "grok-build", agent_version: "1.0.70", model: "grok-4.7" };

it("opens a preference run's votes under its row, naming each vote's reviewer, pick and the winner so far", async () => {
  const user = userEvent.setup();
  vi.spyOn(namesApi, "fetchPersonNames").mockImplementation(answerNames(new Map([["dev-admin", { name: "Dev Admin", role: "admin" }]])));
  const read = vi.spyOn(reviewsApi, "fetchTrialHumanReview").mockResolvedValue({
    trial_id: "9102d13f-0000-4000-8000-000000000001", job_id: null,
    human_preference: { machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 0, decided_count: 1, leading: false },
    decisions: [{ reviewer_id: "dev-admin", round_number: 1, label: "C", outcome: "favorite", chosen: false, saved_at: "2026-11-02T22:58:51Z", chosen_runs: [PICK] }],
    leaders: [{ ...PICK, preferred_count: 1, decided_count: 1 }],
  });
  renderTable(<CompletedRunsTable ariaLabel="Graded runs" runs={[run({
    trialIds: ["9102d13f-0000-4000-8000-000000000001"],
    humanPreference: { role: "execution_integrity", reviewEnabled: true, preferred: 0, decided: 1, leading: false },
  })]} />);
  expect(read).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Preferred 0 of 1: show votes" }));

  const votes = await screen.findByRole("table", { name: "Votes" });
  for (const heading of within(votes).getAllByRole("columnheader")) expect(heading).toHaveClass("font-sans", "font-bold", "text-text");
  const [vote, winner] = within(votes).getAllByRole("row").slice(1);
  expect(await within(vote!).findByText("Dev Admin")).toBeInTheDocument();
  expect(vote).not.toHaveTextContent("dev-admin");
  expect(vote).toHaveTextContent("Round 1");
  expect(vote).toHaveTextContent("Chose another output");
  expect(vote).toHaveTextContent("grok-build 1.0.70");
  expect(within(vote!).getByRole("link", { name: "grok-4.7" })).toHaveAttribute("href", `/trials/${PICK.trial_id}`);
  expect(winner).toHaveTextContent("Winner so far");
  expect(winner).toHaveTextContent("Preferred 1 of 1");
  expect(within(winner!).getByRole("link", { name: "grok-4.7" })).toBeInTheDocument();
  expect(read).toHaveBeenCalledWith("9102d13f-0000-4000-8000-000000000001", expect.anything());

  await user.click(screen.getByRole("button", { name: "Preferred 0 of 1: hide votes" }));
  expect(screen.queryByRole("table", { name: "Votes" })).toBeNull();
});

it("names a vote's self-hosted pick as the run tables do, not by its stored alias", async () => {
  const user = userEvent.setup();
  // A self-hosted trial's `model_name`, as `self-hosted.test.ts` reads it.
  const stored = "self-hosted/lmstudio-community/qwen3.8-27b";
  const selfHosted = { ...PICK, agent: "opencode", agent_version: null, model: stored };
  vi.spyOn(reviewsApi, "fetchTrialHumanReview").mockResolvedValue({
    trial_id: "9102d13f-0000-4000-8000-000000000001", job_id: null,
    human_preference: { machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 0, decided_count: 1, leading: false },
    decisions: [{ reviewer_id: "dev-admin", round_number: 1, label: "C", outcome: "favorite", chosen: false, saved_at: "2026-11-02T22:58:51Z", chosen_runs: [selfHosted] }],
    leaders: [{ ...selfHosted, preferred_count: 1, decided_count: 1 }],
  });
  renderTable(<CompletedRunsTable ariaLabel="Graded runs" runs={[run({
    trialIds: ["9102d13f-0000-4000-8000-000000000001"],
    humanPreference: { role: "execution_integrity", reviewEnabled: true, preferred: 0, decided: 1, leading: false },
  })]} />);
  await user.click(screen.getByRole("button", { name: "Preferred 0 of 1: show votes" }));
  const votes = await screen.findByRole("table", { name: "Votes" });
  expect(displayModelName(stored)).toBe("qwen3.8-27b");
  expect(within(votes).getAllByRole("link", { name: "qwen3.8-27b" })).toHaveLength(2);
  expect(within(votes).queryAllByText(stored)).toHaveLength(0);
});

it("sums a configuration's votes on its summary row, leading when one of its runs leads", () => {
  const config = { digest: "same-config", modelProvider: "xai", modelName: "grok-4.7", modelQuantization: null, harness: "grok-build", harnessVersion: "1.0.70", reasoningEffort: "xhigh", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const first = run({ taskId: "task", taskVersion: 4, jobId: "a", trialIds: ["t1"], trialRewards: { t1: 1 }, evaluationConfigurations: [config],
    humanPreference: { role: "execution_integrity", reviewEnabled: true, preferred: 1, decided: 2, leading: true } });
  const second = { ...first, jobId: "b", trialIds: ["t2"], trialRewards: { t2: 1 },
    humanPreference: { role: "execution_integrity" as const, reviewEnabled: true, preferred: 0, decided: 1, leading: false } };
  renderTable(<CompletedRunsTable ariaLabel="Grouped runs" groupRounds runs={[first, second]} />);
  expect(screen.getByText("Preferred 1 of 3 · Leading")).toBeInTheDocument();
  // Each run's votes open on its own row; the summary row has no one run to read.
  expect(screen.queryByRole("button", { name: /show votes/ })).toBeNull();
  expect(screen.queryByText("1.00")).toBeNull();
});

it("opens each run's votes under its own row in an expanded configuration", async () => {
  const user = userEvent.setup();
  const config = { digest: "same-config", modelProvider: "xai", modelName: "grok-4.7", modelQuantization: null, harness: "grok-build", harnessVersion: "1.0.70", reasoningEffort: "xhigh", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const first = run({ taskId: "task", taskVersion: 4, jobId: "a", trialIds: ["9102d13f-0000-4000-8000-000000000001"], evaluationConfigurations: [config],
    humanPreference: { role: "execution_integrity", reviewEnabled: true, preferred: 1, decided: 2, leading: true } });
  const second = { ...first, jobId: "b", trialIds: ["9102d13f-0000-4000-8000-000000000002"],
    humanPreference: { role: "execution_integrity" as const, reviewEnabled: true, preferred: 0, decided: 1, leading: false } };
  const read = vi.spyOn(reviewsApi, "fetchTrialHumanReview").mockResolvedValue(votesRead("favorite", [PICK]));
  renderTable(<CompletedRunsTable ariaLabel="Grouped runs" groupRounds runs={[first, second]} />);
  await user.click(screen.getByRole("button", { name: "2 trials" }));
  await user.click(screen.getByRole("button", { name: "Preferred 1 of 2 · Leading: show votes" }));
  const votes = await screen.findByRole("table", { name: "Votes" });
  expect(votes.closest("tr")?.previousElementSibling).toHaveAttribute("data-trial-row", "9102d13f-0000-4000-8000-000000000001");
  expect(read).toHaveBeenCalledWith("9102d13f-0000-4000-8000-000000000001", expect.anything());
});

it("sums no votes while some of a configuration's runs are still unloaded", () => {
  const config = { digest: "same-config", modelProvider: "xai", modelName: "grok-4.7", modelQuantization: null, harness: "grok-build", harnessVersion: "1.0.70", reasoningEffort: "xhigh", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const loaded = run({ taskId: "task", taskVersion: 4, jobId: "a", trialIds: ["t1"], trialRewards: { t1: 1 }, evaluationConfigurations: [config],
    humanPreference: { role: "execution_integrity", reviewEnabled: true, preferred: 1, decided: 2, leading: true } });
  renderTable(<CompletedRunsTable ariaLabel="Paged runs" groupRounds totals={totals("task", "same-config", { trialCount: 3 })} runs={[loaded]} />);
  expect(screen.queryByText(/Preferred/)).toBeNull();
});

/** A votes read with one reviewer's decision on these rounds and the review's leaders. */
function votesRead(outcome: "favorite" | "none", leaders: readonly (typeof PICK)[]) {
  return {
    trial_id: "9102d13f-0000-4000-8000-000000000001", job_id: null,
    human_preference: { machine_result_role: "execution_integrity" as const, review_enabled: true, preferred_count: 0, decided_count: 1, leading: false },
    decisions: [{ reviewer_id: "dev-admin", round_number: 1, label: "C", outcome, chosen: false, saved_at: "2026-11-02T22:58:51Z", chosen_runs: outcome === "favorite" ? [PICK] : [] }],
    leaders: leaders.map((leader) => ({ ...leader, preferred_count: 1, decided_count: 1 })),
  };
}

const VOTED = { role: "execution_integrity" as const, reviewEnabled: true, preferred: 0, decided: 1, leading: false };

it("names no winner it cannot see as no choice at all", async () => {
  const user = userEvent.setup();
  // The leader was picked in another round of this review, and the reader cannot open it.
  vi.spyOn(reviewsApi, "fetchTrialHumanReview").mockResolvedValue(votesRead("none", []));
  renderTable(<CompletedRunsTable ariaLabel="Graded runs" runs={[run({ trialIds: ["9102d13f-0000-4000-8000-000000000001"], humanPreference: VOTED })]} />);
  await user.click(screen.getByRole("button", { name: "Preferred 0 of 1: show votes" }));
  const votes = await screen.findByRole("table", { name: "Votes" });
  expect(within(votes).getByText("No winner you can open")).toBeInTheDocument();
  expect(within(votes).queryByText("No output chosen yet")).toBeNull();
});

it("reads the votes again each time the row opens, so a peer's newer vote shows", async () => {
  const user = userEvent.setup();
  const read = vi.spyOn(reviewsApi, "fetchTrialHumanReview").mockResolvedValue(votesRead("favorite", [PICK]));
  renderTable(<CompletedRunsTable ariaLabel="Graded runs" runs={[run({ trialIds: ["9102d13f-0000-4000-8000-000000000001"], humanPreference: VOTED })]} />);
  await user.click(screen.getByRole("button", { name: "Preferred 0 of 1: show votes" }));
  await screen.findByRole("table", { name: "Votes" });
  await user.click(screen.getByRole("button", { name: "Preferred 0 of 1: hide votes" }));
  await user.click(screen.getByRole("button", { name: "Preferred 0 of 1: show votes" }));
  await screen.findByRole("table", { name: "Votes" });
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
});

it("keeps the close control on an open votes row after a revision leaves no judged vote", async () => {
  const user = userEvent.setup();
  vi.spyOn(reviewsApi, "fetchTrialHumanReview").mockResolvedValue(votesRead("favorite", [PICK]));
  const { client, rerender } = renderTable(<CompletedRunsTable ariaLabel="Graded runs" runs={[run({ trialIds: ["9102d13f-0000-4000-8000-000000000001"], humanPreference: VOTED })]} />);
  await user.click(screen.getByRole("button", { name: "Preferred 0 of 1: show votes" }));
  await screen.findByRole("table", { name: "Votes" });
  // A peer revised the only judged vote to a skip, which judges nothing.
  rerender(<QueryClientProvider client={client}><CompletedRunsTable ariaLabel="Graded runs" runs={[run({
    trialIds: ["9102d13f-0000-4000-8000-000000000001"], humanPreference: { ...VOTED, decided: 0 } })]} /></QueryClientProvider>);
  await user.click(screen.getByRole("button", { name: "Awaiting review: hide votes" }));
  expect(screen.queryByRole("table", { name: "Votes" })).toBeNull();
});

it("labels an unmatched imported version without inventing a task version", () => {
  renderTable(<CompletedRunsTable ariaLabel="Runs" showVersion runs={[run({ imported: { trialId: "55555555-5555-4555-8555-000000000002", sourceTrialId: null, label: "ungraded", executed: null, earned: null, available: null, usageUsd: null, unpriced: null, comparison: null } })]} />);
  expect(screen.getByText("Version unknown")).toBeVisible();
});
