import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import { TrialGradings } from "./trial-gradings";

const ORIGINAL = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
const OTHER = "26af7554-ad7d-4141-b9bb-d31b12933aa0";

/** One `GET /trials/{id}/gradings` row, as routers/trials.py `get_trial_gradings` writes it. */
function row(trialId: string, purpose: string, counted: boolean, reward: number, model: string) {
  return { trial_id: trialId, job_id: trialId, purpose, counted, job_status: "succeeded", submitted_at: "2026-10-23T12:00:00Z",
    judge: { backend: "codex", model, effort: null }, reward_dimension: "reward", reward,
    rewards: [{ dimension: "reward", value: reward, status: "scored", error: null, attempts: null, kind: null }],
    criterion_results: [{ dimension: "reward", criterion_id: "c1", criterion_name: null, score: reward >= 1 ? 1 : 0, weight: 1, passed: reward >= 1,
      raw: null, reasoning: null, description: null, status: "scored", error: null, attempts: null, kind: null, judge_agent: null, judge_model: null }] };
}

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

/** Render the panel for `trialId` with `rows` served by the gradings route. */
function mount(trialId: string, rows: unknown[]) {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(rows)));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <TrialGradings trialId={trialId} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );
}

it("lists every grading of the run with the counted one first and links the others", async () => {
  mount(ORIGINAL, [row(ORIGINAL, "original", true, 1, "gpt-5.4"), row(OTHER, "additional", false, 0.4, "gpt-5.4-mini")]);

  const table = await screen.findByRole("region", { name: "Gradings of this run" });
  const [, counted, other] = within(table).getAllByRole("row");
  expect(counted).toHaveTextContent("codex · gpt-5.4counted launch judge1.001 of 1succeeded");
  expect(other).toHaveTextContent("codex · gpt-5.4-minianother judge0.400 of 1succeeded");
  expect(within(other).getByRole("link", { name: "codex · gpt-5.4-mini" })).toHaveAttribute("href", `/trials/${OTHER}`);
});

it("lists a queued judge by its status before its grade arrives, with no link", async () => {
  const queued = { ...row(OTHER, "additional", false, 0, "gpt-5.4-mini"), trial_id: null, job_status: "pending", reward: null, reward_dimension: null,
    rewards: [], criterion_results: [] };
  mount(ORIGINAL, [row(ORIGINAL, "original", true, 1, "gpt-5.4"), queued]);

  const table = await screen.findByRole("region", { name: "Gradings of this run" });
  const [, , pending] = within(table).getAllByRole("row");
  expect(pending).toHaveTextContent("codex · gpt-5.4-minianother judge——pending");
  expect(within(pending).queryByRole("link")).toBeNull();
});

it("re-reads a moving grading on its job's change, never on a timer, then stops listening", async () => {
  vi.useFakeTimers();
  installFakeEventSource();
  const queued = { ...row(OTHER, "additional", false, 0, "gpt-5.4-mini"), trial_id: null, job_status: "pending", reward: null, reward_dimension: null,
    rewards: [], criterion_results: [] };
  const done = row(OTHER, "additional", false, 0.4, "gpt-5.4-mini");
  const original = row(ORIGINAL, "original", true, 1, "gpt-5.4");
  let calls = 0;
  vi.stubGlobal("fetch", vi.fn(async () => Response.json((calls++ === 0) ? [original, queued] : [original, done])));
  const { Wrapper } = liveWrapper();
  render(<TrialGradings trialId={ORIGINAL} devUserId="dev-contributor" />, { wrapper: Wrapper });

  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(calls).toBe(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(calls).toBe(1);
  expect(streamSubjects()).toEqual([`job:${OTHER}`, `trial:${ORIGINAL}`]);
  await act(async () => { emitChange([`job:${OTHER}`]); await vi.advanceTimersByTimeAsync(1); });
  expect(calls).toBe(2);
  const table = screen.getByRole("region", { name: "Gradings of this run" });
  expect(within(table).getAllByRole("row")[2]).toHaveTextContent("0.40");
  expect(streamSubjects()).toEqual([]);
});

it("shows nothing for a run graded once", async () => {
  mount(ORIGINAL, [row(ORIGINAL, "original", true, 1, "gpt-5.4")]);
  await vi.waitFor(() => expect(fetch).toHaveBeenCalled());
  expect(screen.queryByRole("region", { name: "Gradings of this run" })).toBeNull();
});
