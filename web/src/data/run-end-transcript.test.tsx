import { QueryClient } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { useLayoutEffect, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as authoring from "./authoring-client";
import * as api from "./client";
import * as fixtures from "./fixtures";
import { useWorkspace, type NavigationIntents } from "./hooks";
import { trialDetail } from "./trial.test-support";
import * as streamApi from "./trial-stream";
import type { TrialStreamEvent } from "./trial-stream";
import { liveSubject } from "@/lib/live-events";
import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";

const JOB = "33333333-3333-4333-8333-333333333333";
const OTHER_JOB = "44444444-4444-4444-8444-444444444444";
const TRIAL = "55555555-5555-4555-8555-555555555555";
const OTHER_TRIAL = "66666666-6666-4666-8666-666666666666";
const TASK = "77777777-7777-4777-8777-777777777777";
const NAME = "made-up__trial";
const REF = `${JOB}:${NAME}`;
const intents: NavigationIntents = { openTrial: vi.fn(), openCriterion: vi.fn() };

/** One agent step as a run streams it. */
const step = (id: number) => ({ step_id: id, source: "agent" as const, message: `step ${id}` });
/** A whole trajectory that states its own cost and answer. */
const trajectory = (count: number) => ({
  schema_version: "ATIF-v1.7", agent: { name: "codex" }, final_metrics: { total_cost_usd: 9.99 },
  steps: Array.from({ length: count }, (_, index) => step(index + 1)),
});
/** The run's last frame when it finished with *count* steps. */
const completed = (count: number): TrialStreamEvent => (
  { type: "complete", data: { state: "complete", trial_id: TRIAL, trajectory: trajectory(count) } });

/** A stream that sends two steps and then waits; the returned call says how the run ended. */
function holdStream() {
  let end: (event: TrialStreamEvent) => void = () => {};
  const ended = new Promise<TrialStreamEvent>((resolve) => { end = resolve; });
  const stream = vi.spyOn(streamApi, "streamTrial").mockImplementation(async (reference, onEvent) => {
    await onEvent({ type: "state", data: { stream_ref: reference, trial_name: NAME, agent_name: "codex",
      model_name: "gpt-live", state: "running", last_step_id: 0 } });
    await onEvent({ type: "step", id: 1, data: step(1) });
    await onEvent({ type: "step", id: 2, data: step(2) });
    await onEvent(await ended);
  });
  return { stream, end: (event: TrialStreamEvent) => act(async () => { end(event); }) };
}

/** The stored trial's paged steps as the API writes them: three steps, one to a page here. */
function pagedSteps(url: string): Response | null {
  if (url.includes("/display/chunks?")) {
    return Response.json({ state: "ready", revision: "r1", next_offset: 1,
      chunks: [{ chunk_index: 0, step_index: 0, part_index: 0, part_count: 1, content: JSON.stringify(step(1)) }] });
  }
  if (!url.includes("/display?")) return null;
  return Response.json({ state: "ready", revision: "r1", chunk_count: 3, total_bytes: 200, reason: null,
    metadata: { schema_version: "ATIF-v1.7", agent: { name: "codex" }, step_count: 3 } });
}

/** Answer the stored trial's reads: its detail row, and the transcript row, which holds no steps. */
function storeRow(detail: Parameters<typeof trialDetail>[1] = {}) {
  const read = vi.spyOn(api, "fetchApiTrial").mockImplementation(async (trialId) =>
    trialDetail(trialId, { job_id: JOB, trial_name: NAME, ...detail }));
  vi.spyOn(api, "fetchTranscript").mockImplementation(async (trialId, _user, row) => {
    if (!row) await api.fetchApiTrial(trialId, "dev-contributor");
    return { ...fixtures.transcript, trialId, model: "gpt-stored", status: "complete", steps: [],
      finalAnswer: undefined, attemptFailure: null, costUsd: 1.23 };
  });
  return read;
}

interface Page { trialId: string | undefined; user: string | undefined; jobId: string | undefined; taskId: string; severalTrials?: boolean }

/** The task page's workspace as its trial id, viewer and job change; *shown* counts the steps of each commit. */
function openPage(first: Partial<Page> = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 0 } } });
  const shown: number[] = [];
  let page: Page = { trialId: REF, user: "dev-contributor", jobId: JOB, taskId: fixtures.TASK_ID, ...first };
  /** The live-events provider around the tab's query client. */
  const wrapper = ({ children }: { children: ReactNode }) => <LiveQueryProvider client={client}>{children}</LiveQueryProvider>;
  const hook = renderHook((props: Page) => {
    const workspace = useWorkspace(props.taskId, props.trialId, intents, props.user, "preview", { jobId: props.jobId, severalTrials: props.severalTrials });
    useLayoutEffect(/** Count only what reached the screen. */ () => { shown.push(workspace.resources.transcript?.steps.length ?? 0); });
    return workspace;
  }, { initialProps: page, wrapper });
  /** Move the page on, returning the index of the first commit it causes. */
  const show = (next: Partial<Page>) => {
    const mark = shown.length;
    page = { ...page, ...next };
    hook.rerender(page);
    return mark;
  };
  /** The transcript on screen now. */
  const transcript = () => hook.result.current.resources.transcript;
  return { client, hook, shown, show, transcript };
}

/** A page following the run's stream, its two steps on screen. */
async function followed(first: Partial<Page> = {}) {
  const stream = holdStream();
  const page = openPage(first);
  await waitFor(() => expect(page.transcript()?.steps).toHaveLength(2));
  return { ...stream, ...page };
}

describe("a run ending while the page follows its stream", () => {
  let asked: string[];
  let answer: (url: string) => Response | null;

  beforeEach(() => {
    window.localStorage.clear();
    installFakeEventSource();
    asked = [];
    answer = () => null;
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      asked.push(String(url));
      return answer(String(url)) ?? new Response(JSON.stringify({ detail: "nothing here" }), { status: 404 });
    }));
  });
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

  it("keeps the streamed steps under the stored header, asking to load no more", async () => {
    answer = pagedSteps;
    storeRow();
    const { end, show, shown, transcript, hook, stream } = await followed();
    await end(completed(3));
    // Before the page moves it has already read the first stored page, which offers more.
    await waitFor(() => expect(hook.result.current.transcriptRead?.hasMore).toBe(true));
    const mark = show({ trialId: TRIAL });
    await waitFor(() => expect(transcript()?.model).toBe("gpt-stored"));
    expect(Math.min(...shown.slice(mark))).toBe(3);
    expect(transcript()?.costUsd).toBe(1.23);
    expect(transcript()?.finalAnswer).toBeUndefined();
    // The viewer reads this as the same run under its stored id.
    expect(transcript()?.continues).toBe(REF);
    expect(hook.result.current.transcriptRead).toMatchObject({ isPending: false, hasMore: false, error: null });
    expect(stream).toHaveBeenCalledTimes(1);
  });

  it("names the run the same from its first step to its stored trial, though the last frame gives the stored id", async () => {
    storeRow();
    const { end, show, transcript } = await followed();
    expect(transcript()?.continues).toBe(REF);
    await end(completed(3));
    // The stream can finish before the job notice moves the page off its reference.
    await waitFor(() => expect(transcript()?.trialId).toBe(TRIAL));
    expect(transcript()?.continues).toBe(REF);
    show({ trialId: TRIAL });
    expect(transcript()?.continues).toBe(REF);
  });

  it("keeps following a stream that says the run ended only after the page moved", async () => {
    answer = pagedSteps;
    storeRow();
    const { end, show, shown, transcript } = await followed();
    const mark = show({ trialId: TRIAL });
    await waitFor(() => expect(transcript()?.model).toBe("gpt-stored"));
    await end(completed(3));
    await waitFor(() => expect(transcript()?.steps).toHaveLength(3));
    expect(Math.min(...shown.slice(mark))).toBe(2);
    expect(transcript()?.finalAnswer).toBeUndefined();
    expect(transcript()?.costUsd).toBe(1.23);
    expect(asked.filter((url) => url.includes("/display"))).toEqual([]);
  });

  it("takes no cost, failure or final answer from the stream while the row is still being read", async () => {
    storeRow();
    vi.spyOn(api, "fetchApiTrial").mockImplementation(() => new Promise(() => {}));
    const { end, show, transcript } = await followed();
    await end({ type: "failed", data: { state: "failed", detail: null, trial_id: TRIAL, trajectory: trajectory(2),
      attempt_failure: { code: "crashed", message: "from the stream", phase: "agent", retryable: false } } });
    await waitFor(() => expect(transcript()?.attemptFailure?.message).toBe("from the stream"));
    show({ trialId: TRIAL });
    expect(transcript()?.steps).toHaveLength(2);
    expect(transcript()).toMatchObject({ costUsd: null, attemptFailure: null, hideMissingCost: true });
    expect(transcript()?.finalAnswer).toBeUndefined();
  });

  it.each([401, 403, 404])("drops them when the stored trial's row is refused with %i", async (status) => {
    storeRow();
    vi.spyOn(api, "fetchApiTrial").mockRejectedValue(new api.ApiRequestError("refused", status));
    const { end, show, transcript } = await followed();
    await end(completed(3));
    show({ trialId: TRIAL });
    await waitFor(() => expect(transcript()?.steps ?? []).toHaveLength(0));
  });

  it("drops them when the task's own read is refused", async () => {
    const read = vi.spyOn(authoring, "loadTaskPreviewWorkspace")
      .mockResolvedValue({ task: { ...fixtures.task, id: TASK }, criteria: fixtures.criteria });
    storeRow();
    const { end, show, transcript, client } = await followed({ taskId: TASK });
    await end(completed(3));
    show({ trialId: TRIAL });
    await waitFor(() => expect(transcript()?.steps).toHaveLength(3));
    read.mockRejectedValue(new authoring.AuthoringRequestError("Task workspace unavailable (403).", 403));
    await act(async () => { await client.invalidateQueries({ queryKey: ["task-preview-workspace"] }); });
    await waitFor(() => expect(transcript()?.steps ?? []).toHaveLength(0));
  });

  it("keeps them when the row read fails for the network", async () => {
    storeRow();
    vi.spyOn(api, "fetchApiTrial").mockRejectedValue(new TypeError("Failed to fetch"));
    const { end, show, shown, transcript, hook, client } = await followed();
    await end(completed(3));
    show({ trialId: TRIAL });
    const mark = shown.length;
    // The page's own read of the row fails, and the query client reports it a tick later.
    await act(async () => { await client.refetchQueries({ queryKey: ["trial", TRIAL] }); });
    await waitFor(() => expect(shown.length).toBeGreaterThan(mark));
    expect(hook.result.current.transcriptRead?.error).toBeTruthy();
    expect(transcript()?.steps).toHaveLength(3);
  });

  it.each([["signed out", undefined], ["another viewer", "dev-other"]])("drops them for good when %s", async (_name, user) => {
    storeRow();
    const { end, show, transcript, stream } = await followed();
    await end(completed(3));
    show({ trialId: TRIAL });
    await waitFor(() => expect(transcript()?.model).toBe("gpt-stored"));
    show({ user });
    expect(transcript()?.steps ?? []).toHaveLength(0);
    show({ user: "dev-contributor" });
    await waitFor(() => expect(transcript()?.model).toBe("gpt-stored"));
    expect(transcript()?.steps ?? []).toHaveLength(0);
    expect(stream).toHaveBeenCalledTimes(1);
  });

  // The page moves to another job, and with it to that job's trial.
  it("gives another job's trial none of them", async () => {
    storeRow();
    const { end, show, shown, transcript } = await followed();
    await end(completed(3));
    await waitFor(() => expect(transcript()?.steps).toHaveLength(3));
    show({ trialId: undefined, jobId: OTHER_JOB });
    expect(transcript()).toBeUndefined();
    const mark = show({ trialId: OTHER_TRIAL });
    await waitFor(() => expect(transcript()?.model).toBe("gpt-stored"));
    expect(Math.max(...shown.slice(mark))).toBe(0);
  });

  it("gives another job's trial none of them while its row is still being read", async () => {
    storeRow();
    vi.spyOn(api, "fetchApiTrial").mockImplementation(() => new Promise(() => {}));
    const { show, shown } = await followed();
    const mark = show({ trialId: OTHER_TRIAL, jobId: OTHER_JOB });
    expect(Math.max(...shown.slice(mark))).toBe(0);
  });

  it("keeps them for the trial the stream itself named, whatever the row calls it", async () => {
    storeRow({ trial_name: "grader__trial" });
    const { end, show, transcript } = await followed();
    await end(completed(3));
    show({ trialId: TRIAL });
    await waitFor(() => expect(transcript()?.model).toBe("gpt-stored"));
    expect(transcript()?.steps).toHaveLength(3);
  });

  it("gives way to the other trial of a job with two", async () => {
    storeRow({ trial_name: "made-up__other" });
    const { show, transcript } = await followed();
    show({ trialId: OTHER_TRIAL });
    await waitFor(() => expect(transcript()?.model).toBe("gpt-stored"));
    await waitFor(() => expect(transcript()?.steps ?? []).toHaveLength(0));
    expect(transcript()?.continues).toBeUndefined();
  });

  it("gives another trial of the job none once the stream has named its own, that row unread", async () => {
    storeRow();
    const { end, show, shown, transcript } = await followed();
    await end(completed(3));
    await waitFor(() => expect(transcript()?.steps).toHaveLength(3));
    vi.spyOn(api, "fetchApiTrial").mockImplementation(() => new Promise(() => {}));
    const mark = show({ trialId: OTHER_TRIAL });
    expect(Math.max(...shown.slice(mark))).toBe(0);
  });

  it("knows a two-VM lane's graded trial by the name the agent pushed", async () => {
    storeRow({ trial_name: "grader__trial", agentTrialName: NAME });
    const { show, transcript } = await followed();
    show({ trialId: TRIAL });
    await waitFor(() => expect(transcript()?.model).toBe("gpt-stored"));
    expect(transcript()?.steps).toHaveLength(2);
  });

  it("gives way to the stored steps when the stream ended without the whole run", async () => {
    storeRow();
    vi.spyOn(streamApi, "fetchRecordedTrajectory").mockResolvedValue({ kind: "trajectory", trajectory: trajectory(5) });
    const { end, show, shown, transcript } = await followed();
    await end({ type: "unsupported", data: { stream_ref: REF, trial_name: NAME, agent_name: "codex",
      model_name: null, state: "unsupported", last_step_id: 2 } });
    const mark = show({ trialId: TRIAL });
    await waitFor(() => expect(transcript()?.steps).toHaveLength(5));
    expect(Math.min(...shown.slice(mark))).toBeGreaterThan(0);
    expect(transcript()?.continues).toBe(REF);
  });

  it.each([["nothing", false], ["only its state", true]])(
    "shows the stored steps when the page moves before a step arrived, the stream having sent %s", async (_name, stated) => {
      answer = pagedSteps;
      storeRow();
      const stream = vi.spyOn(streamApi, "streamTrial").mockImplementation(async (reference, onEvent) => {
        if (stated) await onEvent({ type: "state", data: { stream_ref: reference, trial_name: NAME, agent_name: "codex",
          model_name: "gpt-live", state: "running", last_step_id: 0 } });
        await new Promise(() => {});
      });
      const { show, transcript, hook } = openPage();
      await waitFor(() => expect(stated ? transcript()?.model : stream.mock.calls.length).toBeTruthy());
      show({ trialId: TRIAL });
      await waitFor(() => expect(transcript()?.steps).toHaveLength(1));
      expect(hook.result.current.transcriptRead).toMatchObject({ isPending: false, hasMore: true });
    });

  it("reports none of the stream's failures once the run has ended", async () => {
    answer = pagedSteps;
    storeRow();
    vi.spyOn(streamApi, "streamTrial").mockRejectedValue(new streamApi.TrialStreamError("refused", null, false));
    const { show, transcript, hook } = openPage();
    await waitFor(() => expect(hook.result.current.transcriptRead?.error).toBeTruthy());
    show({ trialId: TRIAL });
    await waitFor(() => expect(transcript()?.steps).toHaveLength(1));
    expect(hook.result.current.transcriptRead?.error).toBeNull();
  });

  it("says the stored steps did not load, under a stream that ended without the whole run", async () => {
    answer = (url) => url.includes("/display") ? Response.json({ detail: "broken" }, { status: 500 }) : null;
    storeRow();
    const { end, show, hook, transcript } = await followed();
    await end({ type: "unsupported", data: { stream_ref: REF, trial_name: NAME, agent_name: "codex",
      model_name: null, state: "unsupported", last_step_id: 2 } });
    show({ trialId: TRIAL });
    await waitFor(() => expect(hook.result.current.transcriptRead?.error).toBeTruthy());
    expect(transcript()?.steps.length).toBeGreaterThan(0);
  });

  it("keeps a trial page's stream once the running trial's row says it finished", async () => {
    let finished: string | null = null;
    storeRow();
    vi.spyOn(api, "fetchApiTrial").mockImplementation(async (trialId) =>
      trialDetail(trialId, { job_id: JOB, trial_name: NAME, finished_at: finished }));
    const { end, shown, transcript, client } = await followed({ trialId: TRIAL, jobId: undefined });
    await end(completed(3));
    await waitFor(() => expect(transcript()?.steps).toHaveLength(3));
    const mark = shown.length;
    finished = "2026-08-27T10:01:00Z";
    await act(async () => { await client.invalidateQueries({ queryKey: ["trial", TRIAL] }); });
    // The query client reports the new row a tick later.
    await waitFor(() => expect(shown.length).toBeGreaterThan(mark));
    expect(Math.min(...shown.slice(mark))).toBe(3);
    expect(transcript()?.steps).toHaveLength(3);
  });

  it("gives another trial of the job none when its row read fails before anything confirms it", async () => {
    storeRow();
    vi.spyOn(api, "fetchApiTrial").mockRejectedValue(new TypeError("Failed to fetch"));
    const { show, transcript, hook } = await followed();
    show({ trialId: OTHER_TRIAL });
    await waitFor(() => expect(hook.result.current.transcriptRead?.error).toBeTruthy());
    expect(transcript()?.steps ?? []).toHaveLength(0);
  });

  it("gives another trial of a job that lists two none while its row is still being read", async () => {
    storeRow();
    vi.spyOn(api, "fetchApiTrial").mockImplementation(() => new Promise(() => {}));
    const { show, shown } = await followed({ severalTrials: true });
    const mark = show({ trialId: OTHER_TRIAL });
    expect(Math.max(...shown.slice(mark))).toBe(0);
  });

  it("keeps a job's two-trial stream for its own trial once that trial's row says so", async () => {
    storeRow();
    const { show, transcript } = await followed({ severalTrials: true });
    show({ trialId: TRIAL });
    await waitFor(() => expect(transcript()?.model).toBe("gpt-stored"));
    await waitFor(() => expect(transcript()?.steps).toHaveLength(2));
    expect(transcript()?.continues).toBe(REF);
  });

  it.each([["nothing else was re-read", false], ["the detail alone was already re-read", true]])(
    "re-reads a running trial's row on the trial's event, so a finished run does not stay running: %s", async (_name, detailFirst) => {
      let finished: string | null = null;
      storeRow();
      vi.spyOn(api, "fetchApiTrial").mockImplementation(async (trialId) =>
        trialDetail(trialId, { job_id: JOB, trial_name: NAME, finished_at: finished }));
      vi.spyOn(api, "fetchTranscript").mockImplementation(async (trialId, _user, row) => ({ ...fixtures.transcript, trialId,
        status: row?.finished_at ? "complete" : "running", steps: [], finalAnswer: undefined, attemptFailure: null }));
      const { transcript, client } = await followed({ trialId: TRIAL, jobId: undefined });
      await waitFor(() => expect(transcript()?.status).toBe("running"));
      finished = "2026-08-27T10:01:00Z";
      // The workbench re-reads only the detail when its job ends.
      if (detailFirst) await act(async () => { await client.invalidateQueries({ queryKey: ["trial", TRIAL, "dev-contributor", "detail"] }); });
      await waitFor(() => expect(streamSubjects()).toContain(liveSubject.trial(TRIAL)));
      await act(async () => { emitChange([liveSubject.trial(TRIAL)!]); });
      await waitFor(() => expect(transcript()?.status).toBe("complete"));
    });
});
