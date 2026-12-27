import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import type { Transcript } from "@/contracts";

import * as analysesApi from "@/data/analyses-client";
import * as api from "@/data/client";
import * as reviewsApi from "@/data/human-reviews-client";
import { rewardsRead, trialDetail } from "@/data/trial.test-support";
import * as hooks from "@/data/hooks";
import { trialDetailQuery } from "@/data/trial-detail-query";

import { TeamTranscripts } from "@/components/team-transcripts";
import { TrialReview } from "./trial-review";
import { trialReviewLayout } from "@/data/layouts";
import { transcriptViewerConfigSchema } from "@/modules/transcript-viewer/manifest";
import { appears } from "@/test/events";
import { loads, loadsSent, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import * as downloadLib from "@/lib/download";
import * as trialStream from "@/data/trial-stream";
import type { TranscriptReadState } from "@/lib/transcript-read";

const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

const lazyHolds = vi.hoisted(() => ({
  transcript: undefined as { promise: Promise<void>; released: boolean } | undefined,
  verifier: undefined as { promise: Promise<void>; released: boolean } | undefined,
}));

vi.mock("@/modules/transcript-viewer/module", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/modules/transcript-viewer/module")>();
  const Actual = actual.default;
  /** Hold the transcript viewer while a test's chunk gate is pending. */
  function HeldTranscript(props: Parameters<typeof Actual>[0]) {
    const hold = lazyHolds.transcript;
    if (hold && !hold.released) throw hold.promise;
    return <Actual {...props} />;
  }
  return { ...actual, default: HeldTranscript };
});

vi.mock("@/modules/verifier-panel/module", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/modules/verifier-panel/module")>();
  const Actual = actual.default;
  /** Hold the verifier panel while a test's chunk gate is pending. */
  function HeldVerifier(props: Parameters<typeof Actual>[0]) {
    const hold = lazyHolds.verifier;
    if (hold && !hold.released) throw hold.promise;
    return <Actual {...props} />;
  }
  return { ...actual, default: HeldVerifier };
});

const TRIAL = "47601005-1236-4425-9c77-c713e1f56d09";
const SOURCE = "96dc37c7-3887-40ce-af12-b36b12301553";

/** An import's record as `fetchApiTrial` returns it. */
function imported(overrides: Record<string, unknown> = {}) {
  return {
    sourceTrialId: SOURCE,
    label: "regrade" as const,
    earned: 3,
    available: 5,
    revision: "cafebabe",
    seats: { lead: { role: "lead", cli: "codex", model: "gpt-6", effort: "high", version: "0.1.0" } },
    ...overrides,
  };
}

/** Answer the traces read with *names*, everything else stays absent. */
function stubTraces(names: string[]) {
  vi.stubGlobal("fetch", vi.fn((url: string) => Promise.resolve(
    new URL(url, "http://test").pathname.endsWith("/artifacts")
      ? Response.json(names.map((name) => ({
          name, kind: "agent-trajectory", media_type: "application/json", size_bytes: 4,
        })))
      : new Response("{}", { status: 404 }),
  )));
}
const RUN_JOB = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";

/** Each trial read so far, as whether it asked for the regrade fields. */
const trialReads = () => vi.mocked(api.fetchApiTrial).mock.calls.map(([, , options]) => options?.gradingActions ?? false).sort();

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  lazyHolds.transcript = undefined;
  lazyHolds.verifier = undefined;
});

/** Render the whole trial page for *trialId* with no transcript yet and a finished run. */
function renderPage(trialId: string, transcript?: Transcript, detail: Record<string, unknown> = {}, refusal: "off" | null = null, traces?: string[] | "fail" | 403 | ReturnType<typeof listReads>, transcriptRead?: TranscriptReadState) {
  /** Keep the detail observer the real workspace mounts while stubbing panel data. */
  function useObservedWorkspace(_taskId: string | undefined, selectedTrialId: string | undefined, _intents: unknown, userId?: string) {
    useQuery({
      ...trialDetailQuery(selectedTrialId ?? "", userId ?? ""),
      enabled: Boolean(selectedTrialId && userId && api.isApiTrialId(selectedTrialId)),
    });
    return {
      resources: transcript ? { transcript } : {},
      actions: {},
      isLoading: false,
      error: null,
      transcriptRead,
    } as unknown as ReturnType<typeof hooks.useWorkspace>;
  }
  vi.spyOn(hooks, "useWorkspace").mockImplementation(useObservedWorkspace);
  if (api.isApiTrialId(trialId)) {
    vi.spyOn(api, "fetchApiTrial").mockResolvedValue(trialDetail(trialId, { job_id: RUN_JOB, ...detail }));
  }
  vi.spyOn(api, "fetchTrialLinks").mockResolvedValue({
    taskId: typeof detail.task_id === "string" ? detail.task_id : null,
    jobId: RUN_JOB,
    readableJobId: "readable_job_id" in detail ? (detail.readable_job_id as string | null) : RUN_JOB,
  });
  vi.spyOn(api, "fetchJob").mockResolvedValue({ id: RUN_JOB, status: "succeeded", submittedBy: "dev-contributor" } as api.PlatformJob);
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    plugin: "run-analysis",
    version: "0.3.0",
    targets: ["round", "run_group", "jobs"],
    refusal,
  });
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  // The page's other reads (verifier, grading retry) are not this test's subject.
  if (traces === "fail" || traces === 403) {
    vi.stubGlobal("fetch", vi.fn((url: string) => Promise.resolve(
      new URL(url, "http://test").pathname.endsWith("/artifacts")
        ? new Response("{}", { status: traces === 403 ? 403 : 500 })
        : new Response("{}", { status: 404 }),
    )));
  } else if (typeof traces === "function") vi.stubGlobal("fetch", vi.fn(traces));
  else if (traces) stubTraces(traces);
  else vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("{}", { status: 404 })));
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const page = render(
    <QueryClientProvider client={queries}>
      <TrialReview trialId={trialId} />
    </QueryClientProvider>,
  );
  return { ...page, queries };
}

/** Hold one lazy module's draw until the returned release runs. */
function holdModule(slot: "transcript" | "verifier") {
  const gate = Promise.withResolvers<void>();
  lazyHolds[slot] = { promise: gate.promise, released: false };
  return () => {
    const hold = lazyHolds[slot];
    if (!hold) return;
    hold.released = true;
    gate.resolve();
  };
}

/** Resolve once *client*'s launch options query has an answer, on the cache's own notification, then let React hear it. */
async function launchOptionsAnswered(client: QueryClient) {
  const answered = () => client.getQueryCache().findAll({ queryKey: ["analyses", "launch-options"] }).some((query) => query.state.status !== "pending");
  if (!answered()) {
    await new Promise<void>((resolve) => {
      const stop = client.getQueryCache().subscribe(() => {
        if (answered()) {
          stop();
          resolve();
        }
      });
    });
  }
  // One timer, queued after the observers' own notify timer, so the DOM shows the answer once act flushes.
  await new Promise((resolve) => setTimeout(resolve, 0));
}

it("mounts SE analyze on an API trial's page, beside Harbor's controls", async () => {
  renderPage(TRIAL);

  expect(await screen.findByRole("button", { name: "SE analyze" })).toBeVisible();
});

it("stays open when a re-read of its trial fails for any reason but a refusal", async () => {
  const { queries } = renderPage(TRIAL);
  const button = await screen.findByRole("button", { name: "SE analyze" });
  vi.mocked(api.fetchTrialLinks).mockRejectedValue(new api.ApiRequestError("down", 502));
  await act(async () => {
    await queries.invalidateQueries({ queryKey: hooks.queryKeys.trialTask(TRIAL, "dev-contributor") });
    // One timer, queued after the observers' own notify timer, so the page has heard the failure.
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(queries.getQueryState(hooks.queryKeys.trialTask(TRIAL, "dev-contributor"))?.status).toBe("error");
  expect(button).toBeInTheDocument();
});

/** Mount a retained transcript alongside the real trial navigation controls. */
function renderRetainedTrial(detail: Record<string, unknown>) {
  const transcript = hooks.transcriptFromAtif(TRIAL, {
    schema_version: "ATIF-v1.7",
    agent: { name: "test-agent", model_name: "test-model" },
    steps: [{ step_id: 1, source: "agent", message: "Retained playback step." }],
  }, "complete");
  return renderPage(TRIAL, transcript, { task_id: RUN_JOB, ...detail });
}

it.each([{}, { navigation_task_id: null }])("keeps retained playback when the task target is absent: %j", async (detail) => {
  renderRetainedTrial(detail);
  expect(await appears(() => screen.queryByText("Retained playback step."))).toBeVisible();
  expect(screen.queryByRole("button", { name: /Open task/ })).toBeNull();
  expect(screen.queryByRole("link", { name: /Open task/ })).toBeNull();
  expect(screen.queryByRole("tab", { name: "Rubric" })).toBeNull();
});

it("keeps retained playback without calling fetchJob when readable_job_id is null", async () => {
  renderRetainedTrial({ readable_job_id: null });
  expect(await appears(() => screen.queryByText("Retained playback step."))).toBeVisible();
  expect(vi.mocked(api.fetchJob)).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
  expect(screen.queryByRole("link", { name: "View analysis" })).toBeNull();
});

it("opens the exact task on Enter after a fresh authorized trial read", async () => {
  renderRetainedTrial({ navigation_task_id: RUN_JOB });
  const button = await appears(() => screen.queryByRole("button", { name: /Open task/ }));
  const destination = Promise.withResolvers<string>();
  push.mockImplementationOnce(destination.resolve);
  button.focus();
  await userEvent.setup({ delay: null }).keyboard("{Enter}");
  expect(await destination.promise).toBe(`/tasks/${RUN_JOB}`);
  // The page's read, the one with the regrade fields, and the page's fresh read on Enter.
  expect(trialReads()).toEqual([false, false, true]);
  expect(screen.getByText("Retained playback step.")).toBeVisible();
  expect(screen.queryByRole("tab", { name: "Rubric" })).toBeNull();
});

it("retires the invalidated task action while preserving the trial playback", async () => {
  const { queries } = renderRetainedTrial({ navigation_task_id: RUN_JOB });
  await appears(() => screen.queryByRole("button", { name: /Open task/ }));
  const started = Promise.withResolvers<void>();
  const pending = Promise.withResolvers<Awaited<ReturnType<typeof api.fetchApiTrial>>>();
  vi.mocked(api.fetchApiTrial).mockImplementationOnce(() => {
    started.resolve();
    return pending.promise;
  });
  let refresh: Promise<void> | undefined;
  await act(async () => {
    refresh = queries.invalidateQueries({ queryKey: trialDetailQuery(TRIAL, "dev-contributor").queryKey, exact: true });
    await started.promise;
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(screen.getByText("Retained playback step.")).toBeVisible();
  expect(screen.queryByRole("button", { name: /Open task/ })).toBeNull();
  expect(screen.queryByRole("tab", { name: "Rubric" })).toBeNull();
  await act(async () => {
    pending.resolve(trialDetail(TRIAL, { task_id: RUN_JOB, navigation_task_id: null }));
    await refresh;
  });
  expect(screen.getByText("Retained playback step.")).toBeVisible();
  expect(screen.queryByRole("button", { name: /Open task/ })).toBeNull();
});

it("shares one read of the regrade fields between the retained verifier and Retry grading", async () => {
  renderPage(TRIAL);
  await screen.findByRole("button", { name: "SE analyze" });
  await screen.findByText("Not graded");
  await waitFor(() => expect(trialReads()).toEqual([false, true]));
  expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).split("?")[0].endsWith(`/trials/${TRIAL}`))).toBe(false);
});

it("lists saved preference decisions when the trial has no readable verdict", async () => {
  const preference = { machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 1, decided_count: 1, leading: true };
  const picked = { trial_id: TRIAL, agent: "grok-build", agent_version: "1.0.70", model: "grok-4.7" };
  vi.spyOn(reviewsApi, "fetchTrialHumanReview").mockResolvedValue({
    trial_id: TRIAL, job_id: RUN_JOB, human_preference: preference as reviewsApi.TrialHumanReview["human_preference"],
    decisions: [{ reviewer_id: "dev-admin", round_number: 1, label: "B", outcome: "favorite", chosen: true, saved_at: "2026-11-02T22:58:51Z", chosen_runs: [picked] }],
    leaders: [{ ...picked, preferred_count: 1, decided_count: 1 }],
  });
  renderPage(TRIAL, undefined, { human_preference: preference });

  await screen.findByText("Not graded");
  expect(await screen.findByRole("region", { name: "Human preference" })).toHaveTextContent("Preferred 1 of 1");
});

/** A rewards read that fails is a failed read, not a trial without a grade. */
it.each([500, 403])("shows the error and Retry, not Not graded, when the rewards read answers %i", async (status) => {
  renderPage(TRIAL);
  let failing = true;
  vi.mocked(fetch).mockImplementation(async (url) =>
    (failing && String(url).includes("/rewards") ? new Response("{}", { status }) : null)
    ?? rewardsRead(String(url), [{ dimension: "reward", value: 1, status: "scored" }])
    ?? new Response("{}", { status: 404 }));

  const failure = await screen.findByText(`Unable to load Harbor rewards: Trial traces request failed with HTTP ${status}`);
  expect(screen.queryByText("Not graded")).toBeNull();

  failing = false;
  await userEvent.click(within(failure).getByRole("button", { name: "Retry" }));
  expect(await appears(() => screen.queryByLabelText("trial reward"))).toHaveTextContent("1.00");
});

it("names a worked no-answer's 0 without claiming a board counts this trial", async () => {
  renderPage(TRIAL, undefined, { score_reason: "no_answer", no_answer_counts: true });
  vi.mocked(fetch).mockImplementation(async (url) =>
    rewardsRead(String(url), [{ dimension: "reward", value: 0, status: "scored" }])
    ?? new Response("{}", { status: 404 }));

  expect(await screen.findByText("no answer")).toHaveAttribute(
    "title",
    "The agent worked but wrote no final answer, so the verifier scored it 0 without judging.",
  );
});

it("names a refusal's 0 in the trial header", async () => {
  renderPage(TRIAL, undefined, { score_reason: "refusal" });
  vi.mocked(fetch).mockImplementation(async (url) =>
    rewardsRead(String(url), [{ dimension: "reward", value: 0, status: "scored" }])
    ?? new Response("{}", { status: 404 }));

  expect(await screen.findByText("refusal")).toBeInTheDocument();
  expect(screen.queryByText("no answer")).toBeNull();
});

/** STA-67: a refusal that blames the task's own reference solution says what that means. */
it("says a reference-solution refusal is a task defect", async () => {
  renderPage(TRIAL, undefined, {
    attempt_failure: {
      phase: "verifier",
      code: "verifier_not_scored",
      message: "[grade] NOT SCORED: the reference fails here too",
      retryable: true,
    },
  });
  vi.mocked(fetch).mockImplementation(async (url) =>
    rewardsRead(String(url), []) ?? new Response("{}", { status: 404 }),
  );

  expect(
    await screen.findByText(
      /The task's own reference solution fails this check in this environment/,
    ),
  ).toBeVisible();
});

/** The trial page header names why a scored trial has no leaderboard record. */
it("shows no leaderboard notice in a scored trial's header", async () => {
  // TrialRead.leaderboard_unrecorded, as `trial_read` sets it for a trial with no record.
  renderPage(TRIAL, undefined, {
    leaderboard_unrecorded: { reason: "agent_option_not_accepted", text: "The run used an agent option the leaderboard does not accept." },
  });
  vi.mocked(fetch).mockImplementation(async (url) =>
    rewardsRead(String(url), [{ dimension: "reward", value: 1, status: "scored" }])
    ?? new Response("{}", { status: 404 }));

  await screen.findByRole("button", { name: "SE analyze" });
  expect(screen.queryByText(/Not on the leaderboard/)).toBeNull();
  expect(screen.queryByText(/agent option the leaderboard does not accept/)).toBeNull();
});

it("offers no SE analyze on a replay trial, which has no run of its own", async () => {
  renderPage("retained-trial");

  expect(await screen.findByText("No transcript yet")).toBeVisible();
  expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
  expect(api.fetchTrialLinks).not.toHaveBeenCalled();
});


it("shows a retained partial cost without asserting a subscription", async () => {
  renderPage(TRIAL, {
    trialId: TRIAL, agent: "codex", model: "openrouter/vendor/model", modelProvider: "openrouter", credentialSource: "byo_api_key", judge: null,
    status: "complete", startedAt: "2026-10-12T10:00:00Z", durationMs: 1000,
    costUsd: null, costMeasurementSource: null,
    tokens: { input: null, cache: null, output: null }, steps: [],
    retainedMetrics: { total_trajectories: 8, observed_trajectories: 8,
      estimated_cost_usd: 0.5, estimated_trajectories: 6,
      known_prompt_tokens: null, prompt_tokens_covered_trajectories: 0,
      known_cached_tokens: null, cached_tokens_covered_trajectories: 0, known_completion_tokens: null, completion_tokens_covered_trajectories: 0,
      known_cost_usd: null, cost_usd_covered_trajectories: 0, pricing_basis: "Frozen catalog token rates" },
  });
  expect((await screen.findAllByText("$0.5000 · partial")).length).toBeGreaterThan(0);
  expect(screen.queryByText("subscription")).toBeNull();
});

it("lets the reader resize the transcript and grading panes, keeping the split per browser", async () => {
  localStorage.removeItem("ge.trial-pane-share");
  renderPage(TRIAL);
  const separator = await screen.findByRole("separator", { name: "Resize the transcript and grading panes" });
  const row = separator.parentElement!;
  vi.spyOn(row, "getBoundingClientRect").mockReturnValue({ left: 0, width: 1200 } as DOMRect);
  vi.spyOn(row.firstElementChild!, "getBoundingClientRect").mockReturnValue({ width: 600 } as DOMRect);

  fireEvent.keyDown(separator, { key: "ArrowLeft" });

  expect(row.style.getPropertyValue("--pane-left")).toBe("min(48%, calc(100% - 381px))");
  expect(row.style.getPropertyValue("--pane-floor-right")).toBe("380px");
  expect(row.className).toContain("minmax(var(--pane-floor-left),var(--pane-left,1fr))_1px_minmax(var(--pane-floor-right),1fr)");
  expect(localStorage.getItem("ge.trial-pane-share")).toBe("48");
});

it("anchors the transcript pane, the grades pane and the SE analyze control for the docs", /** Each anchor takes focus only from a reveal, and the SE analyze one holds its control. */ async () => {
  renderPage(TRIAL);
  await screen.findByRole("button", { name: "SE analyze" });

  for (const key of ["trial-transcript", "trial-grades", "trial-analyze"]) {
    const anchor = document.querySelector(`[data-docs-target="${key}"]`);
    expect(anchor, key).toHaveAttribute("tabindex", "-1");
  }
  expect(document.querySelector('[data-docs-target="trial-analyze"]')).toContainElement(screen.getByRole("button", { name: "SE analyze" }));
});

it("leaves the SE analyze anchor empty, so the docs treat it as hidden, while the reader has no control", /** An empty anchor hides itself, so a reveal shows its notice instead of focusing nothing. */ async () => {
  const { queries } = renderPage(TRIAL, undefined, {}, "off");

  const anchor = await waitFor(() => {
    const node = document.querySelector('[data-docs-target="trial-analyze"]');
    expect(node).not.toBeNull();
    return node as HTMLElement;
  });
  await waitFor(() => expect(analysesApi.fetchAnalysisLaunchOptions).toHaveBeenCalled());
  // The anchor is empty while the launch options load too, so wait for the cache to answer them.
  await act(() => launchOptionsAnswered(queries));

  expect(anchor).toBeEmptyDOMElement();
  expect(anchor).toHaveClass("empty:hidden");
});

it("shows collapsed thinking rows and thinking tokens on TrialReview from the projected trajectory", async () => {
  const transcriptConfig = transcriptViewerConfigSchema.parse(
    trialReviewLayout.slots.transcript.instances[0]?.config,
  );
  expect(transcriptConfig.showThinking).toBe(true);
  expect(transcriptConfig.showTokens).toBe(true);
  expect(transcriptConfig.expandPayloads).toBe(false);

  const projected = hooks.transcriptFromAtif(
    TRIAL,
    {
      schema_version: "ATIF-v1.7",
      agent: { name: "claude-code", model_name: "claude-sonnet-5" },
      steps: [
        {
          step_id: 1,
          source: "agent",
          reasoning_content: "Double-check the spreadsheet formula.",
          message: "Checked formula.",
          metrics: {
            prompt_tokens: 500,
            completion_tokens: 90,
            extra: { output_tokens_details: { thinking_tokens: 43 } },
          },
        },
      ],
    },
    "complete",
  );
  renderPage(TRIAL, projected);

  expect(await screen.findByText("43 thinking")).toBeInTheDocument();
  expect(screen.queryByText("original trial")).not.toBeInTheDocument();
  expect(screen.getByText(/500↓ 90↑ 43 thinking/)).toBeInTheDocument();
  const toggle = screen.getByRole("button", { name: /thinking/i });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByText("Double-check the spreadsheet formula.")).not.toBeInTheDocument();

  fireEvent.click(toggle);
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByText("Double-check the spreadsheet formula.")).toBeInTheDocument();
});

it("shows an import's points and label, and links an ungraded regrade to its original", async () => {
  renderPage(TRIAL, undefined, {
    imported: imported({ earned: null, available: null }),
  });

  expect(await screen.findByText("regrade")).toBeInTheDocument();
  expect(screen.queryByText(/\/ /)).not.toBeInTheDocument();
  const link = screen.getByRole("link", { name: "original trial" });
  expect(link).toHaveAttribute("href", `/trials/${SOURCE}`);
});

it("shows an ordinary scored import's points with no label chip and no original link", async () => {
  renderPage(TRIAL, undefined, { imported: imported({ sourceTrialId: null, label: null }) });

  expect(await screen.findByText("3 / 5")).toBeInTheDocument();
  expect(screen.queryByText(/^(control|partial|regrade|ungraded|null)$/)).not.toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "original trial" })).not.toBeInTheDocument();
});

it("names every recorded seat missing when the trial's files are gone", async () => {
  const { lead } = imported().seats;
  renderPage(TRIAL, undefined, { imported: imported({ seats: { lead, reviewer: { ...lead, role: "reviewer" } } }) });

  expect(await screen.findAllByText("trace missing")).toHaveLength(2);
  expect(screen.getByText("agent/lead/trajectory.json")).toBeInTheDocument();
  expect(screen.getByText("agent/reviewer/trajectory.json")).toBeInTheDocument();
});

it("names a recorded seat whose trajectory file is absent, and offers a transcript when no roster was recorded", async () => {
  const { unmount } = renderPage(TRIAL, undefined, { imported: imported() }, null, [
    "agent/trajectory.json",
  ]);
  expect(await screen.findByText("3 / 5")).toBeInTheDocument();
  expect(screen.getByText("regrade")).toBeInTheDocument();
  expect(screen.getByText("trace missing")).toBeInTheDocument();
  expect(screen.getByText("agent/lead/trajectory.json")).toBeInTheDocument();
  unmount();

  renderPage(TRIAL, undefined, { imported: imported({ seats: {} }) }, null, [
    "agent/lead/trajectory.json",
  ]);
  expect(await screen.findByRole("button", { name: "lead" })).toBeInTheDocument();
  expect(screen.queryByText("trace missing")).not.toBeInTheDocument();
});

it("counts a seat's trace in any step, and still names a seat with none", async () => {
  const { lead } = imported().seats;
  renderPage(
    TRIAL,
    undefined,
    { imported: imported({ seats: { lead, reviewer: { ...lead, role: "reviewer" } } }) },
    null,
    ["steps/two/agent/lead/trajectory.json"],
  );
  expect(await screen.findByRole("button", { name: "two · lead" })).toBeInTheDocument();
  expect(screen.getAllByText("trace missing")).toHaveLength(1);
  expect(screen.getByText("agent/reviewer/trajectory.json")).toBeInTheDocument();
});

it("names no missing trace when the traces read fails", async () => {
  const page = renderPage(TRIAL, undefined, { imported: imported() }, null, "fail");
  expect(await screen.findByText("3 / 5")).toBeInTheDocument();
  await waitFor(() => expect(page.queries.getQueryState(["trial", TRIAL, "traces", "dev-contributor"])?.status).toBe("error"));
  expect(screen.queryByText("trace missing")).not.toBeInTheDocument();
});

it("keeps the missing trace and the transcripts it had shown when the traces are read again and fail", async () => {
  const { lead } = imported().seats;
  const page = renderPage(
    TRIAL, undefined, { imported: imported({ seats: { lead, reviewer: { ...lead, role: "reviewer" } } }) }, null, ["agent/lead/trajectory.json"],
  );
  expect(await screen.findByText("trace missing")).toBeInTheDocument();
  vi.stubGlobal("fetch", vi.fn().mockImplementation(async () => new Response("{}", { status: 500 })));
  const key = trialStream.tracesQueryKey(TRIAL, "dev-contributor", false);
  await act(() => page.queries.invalidateQueries({ queryKey: key }));
  await waitFor(() => expect(page.queries.getQueryState(key)?.status).toBe("error"));
  expect(screen.getByText("trace missing")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "lead" })).toBeInTheDocument();
});

const NO_FILES = "This run left no readable files, or they have been cleaned up.";

/** A list read that fails is a failed read, not a run that left no files. */
it.each([["fail", 500], [403, 403]] as const)("shows the error and Retry, not an empty list, when the file list read is %s", async (read, status) => {
  renderPage(TRIAL, undefined, {}, null, read);
  const failure = await screen.findByText(`Failed to load traces: Trial traces request failed with HTTP ${status}`);
  expect(screen.queryByText(NO_FILES)).toBeNull();

  let answer: (response: Response) => void = () => {};
  vi.mocked(fetch).mockImplementation(() => new Promise<Response>((resolve) => { answer = resolve; }));
  await userEvent.click(within(failure).getByRole("button", { name: "Retry" }));
  // The retry shows itself: with nothing read, the section goes back to loading.
  expect(screen.getByText("loading traces…")).toBeInTheDocument();
  await act(async () => answer(Response.json([{ name: "agent/trajectory.json", kind: "agent-trajectory", media_type: "application/json", size_bytes: 4 }])));
  expect(await screen.findByText("agent/trajectory.json")).toBeInTheDocument();
});

/** The trial page's two list reads: *traces* answers the one without outputs, *outputs* the full one. */
function listReads(traces: () => Promise<Response>, outputs: () => Promise<Response>) {
  return (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://test");
    if (!url.pathname.endsWith("/artifacts")) return Promise.resolve(new Response("{}", { status: 404 }));
    return url.searchParams.get("outputs") === "false" ? traces() : outputs();
  };
}

const TRACE_ROW = { name: "agent/trajectory.json", kind: "agent-trajectory", media_type: "application/json", size_bytes: 4 };
const OUTPUT_ROW = { name: "artifacts/report.md", kind: "output-file", media_type: "text/markdown", size_bytes: 9 };

it("shows the traces, and says the outputs are loading, while the outputs are still being listed", async () => {
  renderPage(TRIAL, undefined, {}, null, listReads(async () => Response.json([TRACE_ROW]), () => new Promise<Response>(() => undefined)));

  expect(await screen.findByText("agent/trajectory.json")).toBeInTheDocument();
  expect(screen.getByText("loading outputs…")).toBeInTheDocument();
});

it("says the outputs could not be listed, keeps the traces, and lists them on Retry", async () => {
  renderPage(TRIAL, undefined, {}, null, listReads(async () => Response.json([TRACE_ROW]), async () => new Response("{}", { status: 503 })));

  const failure = await screen.findByText("Failed to load outputs: Trial traces request failed with HTTP 503");
  expect(screen.getByText("agent/trajectory.json")).toBeInTheDocument();
  expect(screen.queryByText(/^Failed to load traces/)).toBeNull();

  vi.mocked(fetch).mockImplementation(listReads(async () => Response.json([TRACE_ROW]), async () => Response.json([TRACE_ROW, OUTPUT_ROW])));
  await userEvent.click(within(failure.parentElement!).getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("heading", { name: "outputs" })).toBeInTheDocument();
  expect(screen.queryByText("loading outputs…")).toBeNull();
});

it("says a run left no readable files when the list read answers empty", async () => {
  renderPage(TRIAL, undefined, {}, null, []);
  expect(await screen.findByText(NO_FILES)).toBeInTheDocument();
  expect(screen.queryByText(/^Failed to load traces/)).toBeNull();
});

const LOG_ROW = { name: "live/combined.log", kind: "task-log", media_type: "text/plain", size_bytes: 70 };
const LOG_TEXT = "10:00:01  planner  says  Start.\n10:00:02  builder  runs  make test\n    2 passed\n";
/** One agent's transcript row of a team run. */
const seatRow = (seat: string) => ({ ...TRACE_ROW, name: `agent/${seat}/trajectory.json` });
const SEAT_TRAJECTORY = JSON.stringify({
  schema_version: "ATIF-v1.7",
  agent: { name: "claude-code" },
  steps: [{ step_id: 1, source: "agent", message: "Orchestrator reply." }],
});

/** Answer the traces list with *rows*, a tiny `display_limit` display read, a raw seat body, and the stub log; *asked* keeps every address read. */
function teamReads(rows: readonly object[], asked: string[] = []) {
  return /** Serve *input* from *rows* and tiny mocked seat and log responses. */ (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://test");
    asked.push(url.pathname.replace(/^.*\/trials\/[^/]+/, "") + url.search);
    if (url.pathname.endsWith("/artifacts")) return Promise.resolve(Response.json(url.searchParams.get("outputs") === "false" ? rows : []));
    if (url.pathname.endsWith(`/${LOG_ROW.name}`)) return Promise.resolve(Response.json({ ...LOG_ROW, truncated: false, text: LOG_TEXT }));
    if (url.pathname.endsWith("/display")) {
      return Promise.resolve(Response.json({
        state: "unavailable", revision: "r1", metadata: null, chunk_count: 0, total_bytes: 0, reason: "display_limit",
      }));
    }
    if (url.pathname.endsWith("/artifacts/agent/orchestrator/trajectory.json")) {
      return Promise.resolve(Response.json({
        ...seatRow("orchestrator"), modified_at: null, truncated: false, text: SEAT_TRAJECTORY,
      }));
    }
    return Promise.resolve(new Response("{}", { status: 404 }));
  };
}

it("shows an ended team run its scrolling log and a button for each agent with no auto fetch until clicked, then loads and downloads", async () => {
  const asked: string[] = [];
  renderPage(TRIAL, undefined, { team_members: SEATS }, null, teamReads([LOG_ROW, seatRow("agent1"), seatRow("orchestrator")], asked));

  const log = await screen.findByRole("region", { name: "Combined log" });
  await waitFor(() => expect(log).toHaveTextContent("planner says Start."));
  await userEvent.click(within(log).getByRole("button", { name: "builder" }));
  expect(within(log).getByTestId("live-log-text").textContent).toBe("10:00:02  builder  runs  make test\n    2 passed");
  expect(asked).toContain("/artifacts?outputs=false&task_log=true");
  expect(asked).toContain("/artifacts/live/combined.log?empty_if_unavailable=true&task_log=true");

  const transcripts = await screen.findByRole("region", { name: "Transcripts" });
  const seats = within(transcripts).getByRole("group", { name: "Show the transcript of" });
  expect(within(seats).getAllByRole("button").map((button) => button.textContent)).toEqual(["orchestrator", "agent1"]);
  expect(within(seats).getByRole("button", { name: "orchestrator" })).toHaveAttribute("aria-pressed", "false");
  expect(within(seats).getByRole("button", { name: "agent1" })).toHaveAttribute("aria-pressed", "false");
  expect(within(transcripts).queryByRole("button", { name: "download" })).toBeNull();
  // No seat display, raw preview, or download read fires on page mount (even with display_limit).
  expect(asked.filter((path) => path.includes("/display") || path.includes("agent/orchestrator") || path.includes("agent/agent1") || path.includes("/download"))).toEqual([]);
  // Team, then the log, then the transcripts; nothing is left for Traces to list.
  const order = [screen.getByRole("region", { name: "Team" }), log, seats];
  order.slice(1).forEach((node, index) => expect(order[index]!.compareDocumentPosition(node)).toBe(Node.DOCUMENT_POSITION_FOLLOWING));
  expect(screen.queryByRole("heading", { name: "traces" })).toBeNull();
  expect(screen.queryByText(NO_FILES)).toBeNull();

  // One click selects the agent, loads its transcript, and offers download.
  await userEvent.click(within(seats).getByRole("button", { name: "orchestrator" }));
  expect(within(seats).getByRole("button", { name: "orchestrator" })).toHaveAttribute("aria-pressed", "true");
  expect(await within(transcripts).findByText("Orchestrator reply.")).toBeVisible();
  expect(asked).toContain("/display?artifact_path=agent%2Forchestrator%2Ftrajectory.json");
  expect(asked).toContain("/artifacts/agent/orchestrator/trajectory.json?empty_if_unavailable=true");

  const download = vi.spyOn(trialStream, "fetchTrialTraceDownload")
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValueOnce({ filename: "orchestrator-trajectory.json", blob: new Blob(["{}"]) });
  const saved = vi.spyOn(downloadLib, "saveBlob").mockImplementation(() => {});
  await userEvent.click(within(transcripts).getByRole("button", { name: "download" }));
  expect(download).toHaveBeenCalledWith(TRIAL, "agent/orchestrator/trajectory.json", undefined, { taskLog: undefined });
  const retryBtn = await within(transcripts).findByRole("button", { name: "download failed" });
  await userEvent.click(retryBtn);
  await waitFor(() => expect(saved).toHaveBeenCalledWith("orchestrator-trajectory.json", expect.any(Blob)));
  expect(within(transcripts).getByRole("button", { name: "download" })).toBeInTheDocument();
});

it("resets the chosen agent transcript when the trial or viewer changes", async () => {
  const asked: string[] = [];
  const otherTrial = "96dc37c7-3887-40ce-af12-b36b12301553";
  vi.stubGlobal("fetch", vi.fn(teamReads([seatRow("orchestrator"), seatRow("agent1")], asked)));
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const caps = { canWrite: false, canReview: false, isAdmin: false, isOwner: false };
  const view = render(
    <QueryClientProvider client={queries}>
      <TeamTranscripts trialId={TRIAL} devUserId="dev-contributor" runStatus="complete" capabilities={caps} autoSelect={false} />
    </QueryClientProvider>,
  );

  const firstBtn = await screen.findByRole("button", { name: "orchestrator" });
  expect(firstBtn).toHaveAttribute("aria-pressed", "false");
  await userEvent.click(firstBtn);
  expect(firstBtn).toHaveAttribute("aria-pressed", "true");
  expect(await screen.findByText("Orchestrator reply.")).toBeVisible();

  // Changing trial clears the selection and fires no seat display/raw read until clicked again.
  asked.length = 0;
  view.rerender(
    <QueryClientProvider client={queries}>
      <TeamTranscripts trialId={otherTrial} devUserId="dev-contributor" runStatus="complete" capabilities={caps} autoSelect={false} />
    </QueryClientProvider>,
  );
  const secondBtn = await screen.findByRole("button", { name: "orchestrator" });
  expect(secondBtn).toHaveAttribute("aria-pressed", "false");
  expect(screen.queryByRole("button", { name: "download" })).toBeNull();
  expect(asked.filter((path) => path.includes("/display") || path.includes("agent/orchestrator"))).toEqual([]);

  // Select again, then switch viewer: selection clears with no auto fetch for the new viewer.
  await userEvent.click(secondBtn);
  expect(await screen.findByText("Orchestrator reply.")).toBeVisible();
  asked.length = 0;
  view.rerender(
    <QueryClientProvider client={queries}>
      <TeamTranscripts trialId={otherTrial} devUserId="dev-admin" runStatus="complete" capabilities={caps} autoSelect={false} />
    </QueryClientProvider>,
  );
  const thirdBtn = await screen.findByRole("button", { name: "orchestrator" });
  expect(thirdBtn).toHaveAttribute("aria-pressed", "false");
  expect(screen.queryByRole("button", { name: "download" })).toBeNull();
  expect(asked.filter((path) => path.includes("/display") || path.includes("agent/orchestrator"))).toEqual([]);
});

it("shows no transcripts and keeps the Traces 403 error when a team's traces read is refused", async () => {
  renderPage(TRIAL, undefined, { team_members: SEATS }, null, 403);
  expect(await screen.findByText(/Failed to load traces.*403/)).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Transcripts" })).toBeNull();
});

it("keeps a team's other traces as rows beside its agents' buttons", async () => {
  const details = { name: "verifier/reward-details.json", kind: "reward-details", media_type: "application/json", size_bytes: 9 };
  renderPage(TRIAL, undefined, {}, null, teamReads([seatRow("agent1"), details]));

  expect(await screen.findByRole("button", { name: "agent1" })).toBeInTheDocument();
  expect(screen.getByText("verifier/reward-details.json")).toBeInTheDocument();
  expect(screen.queryByText("agent/agent1/trajectory.json")).toBeNull();
});

it("keeps an ordinary one-agent trial on its trace row with no team transcripts section", async () => {
  renderPage(TRIAL, undefined, {}, null, teamReads([TRACE_ROW]));

  expect(await screen.findByText("agent/trajectory.json")).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Transcripts" })).toBeNull();
  expect(screen.queryByRole("region", { name: "Combined log" })).toBeNull();
});

it.each([["the task names none", []], ["the file is empty", [{ ...LOG_ROW, size_bytes: 0 }]]])(
  "shows no log, not an empty box, when %s", async (_why, extra) => {
    renderPage(TRIAL, undefined, {}, null, teamReads([TRACE_ROW, ...extra]));

    expect(await screen.findByText("agent/trajectory.json")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Combined log" })).toBeNull();
    expect(screen.queryByText("live/combined.log")).toBeNull();
  },
);

it("keeps the listed files when a later read of the list fails", async () => {
  const page = renderPage(TRIAL, undefined, {}, null, ["agent/trajectory.json"]);
  expect(await screen.findByText("agent/trajectory.json")).toBeInTheDocument();

  vi.mocked(fetch).mockResolvedValue(new Response("{}", { status: 500 }));
  await act(async () => {
    await page.queries.refetchQueries({ queryKey: ["trial", TRIAL, "traces"] });
    // One timer, queued after the observers' own notify timer, so the page has drawn the failed read.
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(page.queries.getQueryState(["trial", TRIAL, "traces", "dev-contributor"])?.status).toBe("error");
  expect(screen.getByText("agent/trajectory.json")).toBeInTheDocument();
  expect(screen.queryByText(/^Failed to load traces/)).toBeNull();
});

/** Seat rows as the API sends them: the recorded Roll Call trial's (orchestrator made part priced), then three it did not hit. */
const SEATS = api.trialWireSchema.shape.team_members.parse([
  { seat_name: "agent10", observed_cli: "pi", observed_model: "deepseek/deepseek-flash", lifecycle_status: "completed", assigned: true, assignment_count: 1,
    n_steps: 4, n_input_tokens: 12588, n_cache_tokens: 11520, n_output_tokens: 261, cost_usd: null, unpriced_requests: 3 },
  { seat_name: "agent2", role: "worker", planned_cli: "claude", planned_reasoning: "xhigh", observed_cli: "claude-code", observed_model: "claude-sonnet-5-5",
    lifecycle_status: "completed", assigned: true, assignment_count: 1, n_steps: 5, n_input_tokens: 83634, n_cache_tokens: 62405, n_output_tokens: 340,
    cost_usd: 0.094537, unpriced_requests: 0 },
  { seat_name: "agent8", observed_cli: "grok-build", observed_model: "grok-4.7-high", lifecycle_status: "completed", assigned: true, assignment_count: 1,
    n_steps: 7, n_input_tokens: 101060, n_cache_tokens: 74752, n_output_tokens: 1572, cost_usd: 0, unpriced_requests: 7 },
  { seat_name: "orchestrator", observed_cli: "claude-code", observed_model: "claude-opus-5-5", lifecycle_status: "completed", assigned: true,
    assignment_count: 10, n_steps: 11, n_input_tokens: 218379, n_cache_tokens: 185726, n_output_tokens: 1733, cost_usd: 0.332949, unpriced_requests: 2 },
  { seat_name: "spare", planned_cli: "codex", planned_model: "gpt-6-luna", lifecycle_status: "unassigned", assigned: false, assignment_count: 0 },
  { seat_name: "stuck", planned_cli: "codex", planned_model: "gpt-6-luna", lifecycle_status: "startup_failed", assigned: false, startup_error: "codex: not signed in" },
  { seat_name: "later", lifecycle_status: "paused", assigned: null },
]);

/** The Team table's cells, each seat's row under its column headings. */
async function teamTable(): Promise<Record<string, Record<string, string>>> {
  const table = within(await screen.findByRole("region", { name: "Team" })).getByRole("table");
  const [head, ...rows] = within(table).getAllByRole("row");
  const names = within(head).getAllByRole("columnheader").map((cell) => cell.textContent ?? "");
  return Object.fromEntries(rows.map((row) => {
    const cells = [...row.children].map((cell) => cell.textContent ?? "");
    return [cells[0], Object.fromEntries(names.map((name, index) => [name, cells[index]]))];
  }));
}

it("shows what each team seat ran, received and used, and no zero or partial sum as its cost", async () => {
  renderPage(TRIAL, undefined, { team_members: SEATS });

  const team = await teamTable();
  expect(team.agent8).toMatchObject({ State: "completed", Assigned: "yes", Steps: "7", Input: "101,060", Cached: "74,752", Output: "1,572", Cost: "—" });
  expect(team.orchestrator).toMatchObject({ "Messages received": "10", Cost: "—" });
  expect(team["agent2worker"]).toMatchObject({ "Harness and model": "claude-code · claude-sonnet-5-5 · xhigh", Cost: "$0.09" });
  expect(team.agent10.Cost).toBe("—");
  expect(Object.keys(team)).toEqual(["agent2worker", "agent8", "agent10", "later", "orchestrator", "spare", "stuck"]);
});

it("keeps an unassigned seat, a failed start and an unrecorded value apart, each state as stored", async () => {
  renderPage(TRIAL, undefined, { team_members: SEATS });

  const team = await teamTable();
  expect(team.spare).toMatchObject({ "Harness and model": "codex · gpt-6-luna · default effort", State: "unassigned", Assigned: "no", "Messages received": "0", Steps: "—", Cost: "—" });
  expect(team.stuck).toMatchObject({ State: "startup_failedcodex: not signed in", Assigned: "no", "Messages received": "—", Input: "—" });
  expect(team.later).toMatchObject({ "Harness and model": "—", State: "paused", Assigned: "—" });
  expect(screen.getByText("startup_failed")).toHaveClass("text-err");
  expect(screen.getByText("unassigned")).not.toHaveClass("text-err");
});

it("shows no Team section on a trial with no seats", async () => {
  renderPage(TRIAL, undefined, {}, null, ["agent/trajectory.json"]);

  expect(await screen.findByText("agent/trajectory.json")).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Team" })).not.toBeInTheDocument();
});

/** A transcript read as the workspace reports it, settled unless the row says otherwise. */
function readState(overrides: Partial<TranscriptReadState> = {}): TranscriptReadState {
  return { isPending: false, error: null, hasMore: false, isFetching: false, loadedSteps: 0, totalSteps: null, loadMore: vi.fn(), retry: vi.fn(), ...overrides };
}

/** Render the trial page with *read* as its transcript read and *transcript* on screen. */
function renderRead(read: TranscriptReadState, transcript?: Transcript) {
  return renderPage(TRIAL, transcript, {}, null, undefined, read);
}

/** A recorded transcript holding *steps*. */
function recorded(...steps: string[]): Transcript {
  return hooks.transcriptFromAtif(TRIAL, {
    schema_version: "ATIF-v1.7",
    agent: { name: "test-agent", model_name: "test-model" },
    steps: steps.map((message, index) => ({ step_id: index + 1, source: "agent", message })),
  }, "complete");
}

/** How each row of the mark table is arranged: the trial, transcript and verdict reads answer as the row names. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "trial read pending": async () => {
    vi.spyOn(hooks, "useTrialAssociation").mockReturnValue({ isPending: true, data: undefined, error: null } as ReturnType<typeof hooks.useTrialAssociation>);
    renderRead(readState());
    await screen.findByText("loading trial…");
  },
  "transcript pending": async () => {
    renderRead(readState({ isPending: true }));
    await screen.findByText("Not graded");
    expect(screen.getByText("Loading transcript…")).toBeInTheDocument();
  },
  "transcript read failed": async () => {
    renderRead(readState({ error: new Error("transcript unavailable") }));
    await screen.findByText("Not graded");
    expect(screen.getByText("transcript unavailable")).toBeInTheDocument();
  },
  "verdict pending": async () => {
    vi.spyOn(trialStream, "fetchTrialVerifier").mockReturnValue(new Promise(() => undefined));
    renderRead(readState());
    await screen.findByText("Loading verdict…");
    await screen.findByRole("button", { name: "SE analyze" });
  },
  "verdict read failed": async () => {
    vi.spyOn(trialStream, "fetchTrialVerifier").mockRejectedValue(new Error("rewards unavailable"));
    const { queries } = renderRead(readState());
    await screen.findByText("Unable to load Harbor rewards: rewards unavailable");
    expect(queries.getQueryState(["trial", TRIAL, "verifier", "dev-contributor"])?.status).toBe("error");
  },
  "transcript and verdict read": async () => {
    // Later steps still wait for the reader: the first ones are the page's content.
    renderRead(readState({ hasMore: true, loadedSteps: 1, totalSteps: 40 }), recorded("First recorded step."));
    await screen.findByText("Not graded");
    await appears(() => screen.queryByText("First recorded step."));
  },
  "transcript read failed under its steps": async () => {
    renderRead(readState({ error: new Error("transcript unavailable") }), recorded("First recorded step."));
    await screen.findByText("Not graded");
    await appears(() => screen.queryByText("First recorded step."));
    expect(screen.getByText("transcript unavailable")).toBeInTheDocument();
  },
  "transcript read failed under no steps": async () => {
    renderRead(readState({ error: new Error("transcript unavailable") }), recorded());
    await screen.findByText("Not graded");
    await appears(() => screen.queryByText("transcript unavailable"));
  },
  "verdict cached with a retained failure": async () => {
    const page = renderRead(readState());
    vi.mocked(fetch).mockImplementation(async (url) =>
      rewardsRead(String(url), [{ dimension: "reward", value: 1, status: "scored" }]) ?? new Response("{}", { status: 404 }));
    await loadsSent(1);
    vi.spyOn(trialStream, "fetchTrialVerifier").mockRejectedValue(new Error("rewards unavailable"));
    const key = ["trial", TRIAL, "verifier", "dev-contributor"];
    await act(() => page.queries.refetchQueries({ queryKey: key }));
    expect(page.queries.getQueryState(key)).toMatchObject({ status: "error", data: expect.anything() });
    expect(screen.queryByText("Not graded")).not.toBeInTheDocument();
    // Open the page again as a fresh view, which finds the verdict and the failure together.
    vi.mocked(navigator.sendBeacon).mockClear();
    visitFresh(`/trials/${TRIAL}`);
    page.rerender(
      <QueryClientProvider client={page.queries}>
        <TrialReview trialId={TRIAL} />
      </QueryClientProvider>,
    );
  },
};

it("has an arrangement for every trial-review row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("trial-review").map((row) => row.state).sort());
});

it.each(markCases("trial-review"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh(`/trials/${TRIAL}`);
  await MARK_STATES[state]();
  if (marks) await loadsSent(marks);
  expect(loads()).toHaveLength(marks);
});

it("sends its own page_load for a second trial reached without a reload", async () => {
  visitFresh(`/trials/${TRIAL}`);
  const page = renderPage(TRIAL);
  await loadsSent(1);

  window.history.pushState({}, "", `/trials/${SOURCE}`);
  page.rerender(
    <QueryClientProvider client={page.queries}>
      <TrialReview trialId={SOURCE} />
    </QueryClientProvider>,
  );
  // The second trial is still loading, and the first one's view is over: nothing more is sent yet.
  expect(screen.getByText("loading trial…")).toBeInTheDocument();
  expect(loads()).toHaveLength(1);

  await loadsSent(2);
  expect(loads().map((load) => load.path)).toEqual([`/trials/${TRIAL}`, `/trials/${SOURCE}`]);
});

it("waits for the transcript module to draw before sending page_load", async () => {
  const release = holdModule("transcript");
  visitFresh(`/trials/${TRIAL}`);
  renderRead(readState({ hasMore: true, loadedSteps: 1, totalSteps: 40 }), recorded("First recorded step."));
  await screen.findByText("Not graded");
  await screen.findByText("loading module…");
  expect(loads()).toHaveLength(0);
  act(() => release());
  expect(await screen.findByText("First recorded step.")).toBeInTheDocument();
  await loadsSent(1);
  expect(loads()).toHaveLength(1);
});

it("waits for the verifier module to draw before sending page_load", async () => {
  const release = holdModule("verifier");
  visitFresh(`/trials/${TRIAL}`);
  renderPage(
    TRIAL,
    recorded("Recorded step."),
    {},
    null,
    (input: URL | RequestInfo) => Promise.resolve(
      rewardsRead(String(input), [{ dimension: "reward", value: 1, status: "scored" }]) ?? new Response("{}", { status: 404 }),
    ),
    readState(),
  );
  expect(await screen.findByText("Recorded step.")).toBeInTheDocument();
  await screen.findByText("loading module…");
  expect(loads()).toHaveLength(0);
  act(() => release());
  expect(await screen.findByLabelText("trial reward")).toHaveTextContent("1.00");
  await loadsSent(1);
  expect(loads()).toHaveLength(1);
});
