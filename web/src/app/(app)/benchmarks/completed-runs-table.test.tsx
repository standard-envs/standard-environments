import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { Run } from "@/data/runs-client";
import * as runsApi from "@/data/runs-client";
import * as skill2env from "@/data/skill2env-client";
import * as identityStore from "@/lib/identity-store";
import { retainedMetricsSchema } from "@/lib/retained-metrics";
import harborPassAtK from "./fixtures/harbor-pass-at-k.json";

import {
  CompletedRunsTable,
  runContinuationLabel,
  runSkillOverlayLabel,
  runSamplingLabel,
  runModelLabel,
  runReasoningLabel,
} from "./completed-runs-table";

const LEGACY = "openai/sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66";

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
      `${LEGACY} · UD-IQ1_M`,
    );
    // An alias that already names the build is not labelled twice.
    const named = "openai/sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-ud-iq1-m";
    expect(runModelLabel(run({ model: named, modelQuantization: "UD-IQ1_M" }))).toBe(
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
    // An absent effort is unknown, not evidence of a provider default.
    expect(runReasoningLabel(run({ model: "gpt-5.4" }))).toBe("Not recorded");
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

  /** Each owned job offers its menu on its first trial row. */
  it("keeps real job menus on the first owned child and leaves grouped summaries clear", async () => {
    const config = { digest: "same", modelProvider: "openai", modelName: "gpt-6.1", modelQuantization: null, harness: "codex", harnessVersion: "1.0", reasoningEffort: "high", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
    const group = [own, theirs].map((member, index) => ({ ...member, taskId: "task", taskVersion: 1, evaluationConfigurations: [config], trialIds: index === 0 ? ["own-first", "own-second"] : ["other"] }));
    const preview = vi.spyOn(skill2env, "previewOwnerRunDeletion").mockResolvedValue({ preview_token: "tok", job_ids: [own.jobId], expires_at: "2099-01-01T00:00:00Z" });
    const user = userEvent.setup();
    renderTable(<CompletedRunsTable ariaLabel="Grouped deletions" runs={group} groupRounds />);
    expect(screen.queryByRole("button", { name: /Actions for run/ })).not.toBeInTheDocument();
    const toggle = screen.getByRole("button", { name: "3 trials" });
    await user.click(toggle);
    const children = screen.getByRole("table").querySelectorAll<HTMLElement>("[data-trial-row]");
    expect(within(children[0]).getByRole("button", { name: "Actions for run aaaabbbb" })).toBeInTheDocument();
    expect(within(children[1]).queryByRole("button", { name: /Actions for run/ })).not.toBeInTheDocument();
    expect(within(children[2]).queryByRole("button", { name: /Actions for run/ })).not.toBeInTheDocument();
    expect(within(toggle.closest("tr")!).queryByRole("button", { name: /Actions for run/ })).not.toBeInTheDocument();
    await openDelete(user);
    expect(preview).toHaveBeenCalledWith([own.jobId]);
    expect(screen.getByText("Delete this run and its 2 trials?")).toBeInTheDocument();
  });

  it("previews the one run, confirms, deletes it and rereads the run lists", async () => {
    const preview = vi.spyOn(skill2env, "previewOwnerRunDeletion").mockResolvedValue({
      preview_token: "tok", job_ids: [own.jobId], expires_at: "2099-01-01T00:00:00Z",
    });
    const remove = vi.spyOn(skill2env, "deleteOwnerRuns").mockResolvedValue({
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
    vi.spyOn(skill2env, "previewOwnerRunDeletion").mockResolvedValue({
      preview_token: "tok", job_ids: [own.jobId], expires_at: "2099-01-01T00:00:00Z",
    });
    vi.spyOn(skill2env, "deleteOwnerRuns").mockResolvedValue({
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
    vi.spyOn(skill2env, "previewOwnerRunDeletion").mockResolvedValue({
      preview_token: "tok", job_ids: [own.jobId], expires_at: "2099-01-01T00:00:00Z",
    });
    vi.spyOn(skill2env, "deleteOwnerRuns").mockResolvedValue({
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
    vi.spyOn(skill2env, "previewOwnerRunDeletion").mockResolvedValue({
      preview_token: "tok", job_ids: [own.jobId], expires_at: "2099-01-01T00:00:00Z",
    });
    const remove = vi.spyOn(skill2env, "deleteOwnerRuns");
    const user = userEvent.setup();
    renderTable(<CompletedRunsTable ariaLabel="Runs" runs={[own]} />);

    await openDelete(user);
    await user.click(screen.getByRole("button", { name: "Keep" }));
    expect(remove).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Actions for run aaaabbbb" })).toBeInTheDocument();
  });

  it("shows the server's refusal when the run cannot be deleted", async () => {
    vi.spyOn(skill2env, "previewOwnerRunDeletion").mockRejectedValue(
      new skill2env.Skill2EnvRequestError("selected runs are not eligible for deletion", 409),
    );
    const remove = vi.spyOn(skill2env, "deleteOwnerRuns");
    const user = userEvent.setup();
    renderTable(<CompletedRunsTable ariaLabel="Runs" runs={[own]} />);

    await openDelete(user);
    expect(screen.getByRole("alert")).toHaveTextContent("selected runs are not eligible for deletion");
    expect(screen.queryByRole("button", { name: "Delete run" })).toBeNull();
    expect(remove).not.toHaveBeenCalled();
  });

  it("shows the server's reason and offers the menu again when the confirm is refused", async () => {
    vi.spyOn(skill2env, "previewOwnerRunDeletion").mockResolvedValue({
      preview_token: "tok", job_ids: [own.jobId], expires_at: "2099-01-01T00:00:00Z",
    });
    vi.spyOn(skill2env, "deleteOwnerRuns").mockRejectedValue(
      new skill2env.Skill2EnvRequestError("deletion preview expired", 409),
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
    vi.spyOn(skill2env, "previewOwnerRunDeletion").mockResolvedValue({
      preview_token: "tok", job_ids: [own.jobId], expires_at: "2099-01-01T00:00:00Z",
    });
    vi.spyOn(skill2env, "deleteOwnerRuns").mockResolvedValue({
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
  const coverage = partial ? " · partial (6/8 trajectories)" : "";
  expect(screen.getByText(`Input: 1,000${coverage}`)).toBeInTheDocument();
  expect(screen.getByText(`Output: 50${partial ? " · partial (5/8 trajectories)" : ""}`)).toBeInTheDocument();
  expect(screen.getByText("Cached input: 100 · partial (3/8 trajectories)")).toBeInTheDocument();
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
  expect(screen.getByText("Input: 0 · partial (1/1 trajectories + unreported usage)")).toBeInTheDocument();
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
  const { client, rerender } = renderTable(<CompletedRunsTable ariaLabel="Grouped runs" groupRounds moreRoundsAvailable runs={members} />);
  const table = screen.getByRole("table", { name: "Grouped runs" });
  expect(within(table).getAllByRole("row")).toHaveLength(6);
  expect(within(table).getByText("3 loaded rounds")).toBeInTheDocument();
  expect(within(table).getByText("0.50 · partial history")).toBeInTheDocument();
  expect(within(table).queryByText("$0.00 · partial history")).not.toBeInTheDocument();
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
  const { client, rerender } = renderTable(<CompletedRunsTable ariaLabel="History" groupRounds moreRoundsAvailable onShowAllRounds={load} runs={[first]} />);
  await user.click(screen.getByRole("button", { name: "1 trial" }));
  expect(load).toHaveBeenCalledOnce();
  rerender(<QueryClientProvider client={client}><CompletedRunsTable ariaLabel="History" groupRounds runs={[first, { ...first, jobId: "two", trialIds: ["two-trial"], costUsd: 2, skillOverlay: { ...first.skillOverlay!, overlayId: "upload-two", label: "second upload" } }, { ...first, jobId: "different-skills", evaluationConfigurations: [{ ...config, digest: "different-skill-config", agentOptions: { skill_overlay: "different-content" } }], trialIds: ["different-skill-trial"], costUsd: 4, skillOverlay: { ...first.skillOverlay!, manifestDigest: "different-content" } }, { ...first, jobId: "non-owned", trialIds: ["non-owned-trial"], costUsd: 3, skillOverlay: undefined }]} /></QueryClientProvider>);
  expect(screen.getAllByRole("table")).toHaveLength(1);
  expect(screen.getByRole("table").querySelectorAll("[data-trial-row]")).toHaveLength(3);
  expect(screen.queryByText("$6.00")).not.toBeInTheDocument();
  const aggregate = screen.getByText("3 rounds").closest("tr")!;
  expect(within(aggregate).queryByText(/lanes 8/)).not.toBeInTheDocument();
  expect(within(aggregate).queryByText(/first upload/)).not.toBeInTheDocument();
  expect(screen.getByText("3 rounds")).not.toHaveAttribute("title");
  expect(screen.getByText("3 rounds")).not.toHaveAttribute("aria-label");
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


/** Every parent rate stays reachable while each page and child row bounds pass cells. */
it("pages every parent rate and keeps child pass cells linear for long graded histories", async () => {
  const user = userEvent.setup();
  const trialIds = Array.from({ length: 120 }, (_, index) => `trial-${index}`);
  const trialRewards = Object.fromEntries(trialIds.map((id, index) => [id, index === trialIds.length - 1 ? 1 : 0]));
  renderTable(<CompletedRunsTable ariaLabel="Long history" runs={[run({ trialIds, trialRewards })]} />);
  const table = screen.getByRole("table", { name: "Long history" });
  const controls = screen.getByRole("group", { name: "Long history pass rates" });
  const previous = within(controls).getByRole("button", { name: "Previous pass rates" });
  const next = within(controls).getByRole("button", { name: "Next pass rates" });
  expect(previous).toBeDisabled();
  for (let start = 1; start <= trialIds.length; start += 10) {
    const headers = within(table).getAllByRole("columnheader");
    const passHeaders = headers.filter((header) => header.textContent?.startsWith("pass@"));
    expect(passHeaders.map((header) => header.textContent)).toEqual(Array.from({ length: 10 }, (_, index) => `pass@${start + index}`));
    const summary = (table as HTMLTableElement).tBodies[0].rows[0];
    expect(summary.cells.length).toBe(headers.length);
    for (const header of passHeaders) {
      const k = Number(header.textContent!.slice(5));
      expect(summary.cells[headers.indexOf(header)].textContent).toBe(`${(k / trialIds.length * 100).toFixed(2)}%`);
    }
    if (start + 10 <= trialIds.length) await user.click(next);
  }
  expect(next).toBeDisabled();
  previous.focus();
  await user.keyboard("{Enter}");
  expect(within(table).getByRole("columnheader", { name: "pass@101" })).toBeInTheDocument();
  await user.click(next);
  const headers = within(table).getAllByRole("columnheader");

  await user.click(screen.getByRole("button", { name: "120 trials" }));
  const children = Array.from(table.querySelectorAll<HTMLTableRowElement>("[data-trial-row]"));
  expect(children).toHaveLength(trialIds.length);
  for (const child of children) {
    const passCells = Array.from(child.cells).filter((cell) => cell.colSpan === 10);
    expect(passCells).toHaveLength(1);
    expect(passCells[0].textContent).toBe("—");
    expect(Array.from(child.cells).reduce((width, cell) => width + cell.colSpan, 0)).toBe(headers.length);
  }
  const childCellCount = children.reduce((count, child) => count + child.cells.length, 0);
  expect(childCellCount).toBe(children.length * (headers.length - 10 + 1));
});

/** Large histories mount ten pass columns and clamp the page when loaded trials change. */
it("bounds thousands of parent pass rates and clamps the page after history shrinks", async () => {
  const user = userEvent.setup();
  const trialIds = Array.from({ length: 2001 }, (_, index) => `trial-${index}`);
  const trialRewards = Object.fromEntries(trialIds.map((id) => [id, 1]));
  const { client, rerender } = renderTable(<CompletedRunsTable ariaLabel="Changing history" runs={[run({ trialIds, trialRewards })]} />);
  expect(screen.getAllByRole("columnheader").filter((header) => header.textContent?.startsWith("pass@"))).toHaveLength(10);
  expect(screen.getAllByRole("cell")).toHaveLength(20);
  await user.click(screen.getByRole("button", { name: "Next pass rates" }));
  await user.click(screen.getByRole("button", { name: "Next pass rates" }));
  rerender(<QueryClientProvider client={client}><CompletedRunsTable ariaLabel="Changing history" runs={[run({ trialIds: trialIds.slice(0, 12), trialRewards })]} /></QueryClientProvider>);
  expect(screen.getByRole("columnheader", { name: "pass@11" })).toBeInTheDocument();
  expect(screen.getByRole("columnheader", { name: "pass@12" })).toBeInTheDocument();
  expect(screen.queryByRole("columnheader", { name: "pass@13" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Next pass rates" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "Previous pass rates" }));
  expect(screen.getByRole("columnheader", { name: "pass@1" })).toBeInTheDocument();
  rerender(<QueryClientProvider client={client}><CompletedRunsTable ariaLabel="Changing history" runs={[run({ trialIds: trialIds.slice(0, 3), trialRewards })]} /></QueryClientProvider>);
  expect(screen.queryByRole("group", { name: "Changing history pass rates" })).not.toBeInTheDocument();
  expect(screen.getByRole("columnheader", { name: "pass@3" })).toBeInTheDocument();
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
  expect(within(children[0] as HTMLElement).getByText("openai/gpt-6.1")).toBeInTheDocument();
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
  const { client, rerender } = renderTable(<CompletedRunsTable ariaLabel="Singleton" runs={[singleton]} groupRounds moreRoundsAvailable />);
  expect(screen.getByRole("link", { name: "View run" })).toHaveAttribute("href", "/trials/only");
  await user.click(screen.getByRole("button", { name: "1 trial" }));
  rerender(<QueryClientProvider client={client}><CompletedRunsTable ariaLabel="Singleton" runs={[singleton]} groupRounds /></QueryClientProvider>);
  expect(screen.getByRole("link", { name: "View trial 1" })).toBeInTheDocument();
  const toggle = screen.getByRole("button", { name: "1 trial" });
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  await user.click(toggle);
  expect(screen.queryByRole("link", { name: "View trial 1" })).not.toBeInTheDocument();
});

/** Best usage follows score and stable ties, while pass rates use unique graded outcomes. */
it("pairs the best grade with trial usage and computes every eligible pass rate", async () => {
  const evidence = { started_at: null, finished_at: null, agent: "codex", agent_version: null, model: null, reasoning_efforts: [], retained_metrics: null, cost_usd: 0.37, n_input_tokens: 23_000_000, n_output_tokens: 214_121, n_cache_tokens: 20_000_000 };
  const bestRun = run({
    trialIds: ["low", "best", "middle", "best", "ungraded"], trialRewards: { low: 0, best: 1, middle: 0.8, ungraded: null },
    trialSummaries: { best: evidence }, inputTokens: 60_999_179, outputTokens: 476_909, costUsd: 1.07,
  });
  const { client, rerender } = renderTable(<CompletedRunsTable ariaLabel="Best metrics" moreRoundsAvailable runs={[bestRun]} />);
  expect(screen.queryByText("Best trial")).not.toBeInTheDocument();
  expect(screen.getByText("23,214,121 total")).toBeInTheDocument();
  expect(screen.getByText("Cached input: 20,000,000")).toBeInTheDocument();
  expect(screen.getByText("$0.37")).toBeInTheDocument();
  expect(screen.queryByText("61,476,088 total")).not.toBeInTheDocument();
  expect(screen.getByText("33.33%")).toBeInTheDocument();
  expect(screen.getByText("66.67%")).toBeInTheDocument();
  expect(screen.getByText("100.00%")).toBeInTheDocument();
  expect(screen.getByText("33.33%").closest("td")).toHaveAttribute("title", "Full-mark success (grade ≥ 1).");
  expect(screen.queryByRole("columnheader", { name: "pass@4" })).not.toBeInTheDocument();
  rerender(<QueryClientProvider client={client}><CompletedRunsTable ariaLabel="Best metrics" runs={[bestRun]} /></QueryClientProvider>);
  expect(screen.getByText("33.33%").closest("td")).toHaveAttribute("title", "Full-mark success (grade ≥ 1).");
  await userEvent.setup().click(screen.getByRole("button", { name: "4 trials" }));
  const rows = screen.getAllByRole("row");
  const columnCount = within(rows[0]).getAllByRole("columnheader").length;
  for (const row of rows.slice(1)) {
    expect(Array.from((row as HTMLTableRowElement).cells).reduce((width, cell) => width + cell.colSpan, 0)).toBe(columnCount);
  }
});


/** Matches pinned Harbor pass@k outputs for every available k. */
it.each(harborPassAtK.cases)("matches Harbor pass@k fixture: $name", async ({ rewards, passAtK }) => {
  const user = userEvent.setup();
  const trialIds = rewards.map((_, index) => `trial-${index}`);
  const trialRewards = Object.fromEntries(trialIds.map((id, index) => [id, rewards[index]]));
  renderTable(<CompletedRunsTable ariaLabel="Harbor parity" runs={[run({ trialIds, trialRewards })]} />);
  const table = screen.getByRole("table", { name: "Harbor parity" });
  const displayedRates: (string | null)[] = [];
  for (let start = 1; start <= rewards.length; start += 10) {
    const headers = within(table).getAllByRole("columnheader");
    const summary = (table as HTMLTableElement).tBodies[0].rows[0];
    for (const header of headers.filter((header) => header.textContent?.startsWith("pass@"))) {
      displayedRates.push(summary.cells[headers.indexOf(header)].textContent);
    }
    if (start + 10 <= rewards.length) await user.click(screen.getByRole("button", { name: "Next pass rates" }));
  }
  expect(displayedRates).toEqual(passAtK.map((rate) => `${(rate * 100).toFixed(2)}%`));
});

/** Only configuration groups may gain older trials; standalone jobs already have their history. */
it.each(["groupable", "unresolved", "multiple", "missing", "ungrouped"])("qualifies partial history only for groupable rows: %s", (kind) => {
  const config = { digest: "same", modelProvider: "openai", modelName: "gpt-6.1", modelQuantization: null, harness: "codex", harnessVersion: "1.0", reasoningEffort: "high", agentOptions: {}, judge: { backend: "none", model: "", effort: "", modelQuantization: null } };
  const member = run({ taskId: "task", taskVersion: 1, trialIds: ["one", "two"], trialRewards: { one: 0, two: 1 },
    evaluationConfigurations: kind === "missing" ? [] : kind === "multiple" ? [config, { ...config, digest: "other" }] : [config],
    evaluationConfigurationUnresolvedCount: kind === "unresolved" ? 1 : 0 });
  const groupRounds = kind !== "ungrouped";
  const { client, rerender } = renderTable(<CompletedRunsTable ariaLabel="Partial history" runs={[member]} groupRounds={groupRounds} moreRoundsAvailable />);
  expect(screen.getByText(kind === "groupable" ? "1.00 · partial history" : "1.00")).toBeInTheDocument();
  expect(screen.getByText("50.00%").closest("td")).toHaveAttribute("title", kind === "groupable" ? "Partial history: loaded graded trials only." : "Full-mark success (grade ≥ 1).");
  if (kind !== "groupable") expect(screen.queryByText(/partial history/)).not.toBeInTheDocument();
  rerender(<QueryClientProvider client={client}><CompletedRunsTable ariaLabel="Partial history" runs={[member]} groupRounds={groupRounds} /></QueryClientProvider>);
  expect(screen.getByText("1.00")).toBeInTheDocument();
  expect(screen.queryByText(/partial history/)).not.toBeInTheDocument();
  expect(screen.getByText("50.00%").closest("td")).toHaveAttribute("title", "Full-mark success (grade ≥ 1).");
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
  expect(screen.getAllByText("0.00%")).toHaveLength(3);
});
