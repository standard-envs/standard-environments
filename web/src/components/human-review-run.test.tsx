import { act, fireEvent, screen } from "@testing-library/react";
import { QueryClient } from "@tanstack/react-query";
import { beforeEach, expect, it, vi } from "vitest";
import { ApiRequestError } from "@/data/client";
import { fetchRunHumanReview, humanReviewKeys, openHumanReview, type HumanReview } from "@/data/human-reviews-client";
import { useHumanReviewEvents } from "@/lib/use-human-review-events";
import { GROUP, JOB, TASK, pickRunReview, renderRunMenu, reviewedRun } from "./human-review-run.test-support";

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "reviewer" }, capabilities: { canWrite: true, isAdmin: false } }),
}));
vi.mock("@/lib/use-human-review-events", () => ({ useHumanReviewEvents: vi.fn() }));
vi.mock("@/data/human-reviews-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/human-reviews-client")>(),
  fetchRunHumanReview: vi.fn(), openHumanReview: vi.fn(),
}));
vi.mock("./human-review-reader", () => ({
  /** Keep this test on the run entry; the button stands in for a reader opening round 2. */
  HumanReviewReader: ({ initialReview, onSaved }: { initialReview: HumanReview; onSaved: (next: HumanReview) => void }) => <>
    <p>Frozen reader</p>
    <button type="button" onClick={() => onSaved({ ...initialReview, roundNumber: 2,
      collectionId: "0d7cbb6c-7b9e-4c4e-9c55-2f0f1a2b3c4d", presentationId: "5e8d2a91-3b4c-4d5e-8f60-718293a4b5c6" })}>Open next round</button>
  </>,
}));

/** The run entry's read as the API returns it, with *overrides* applied. */
function entry(overrides: Partial<HumanReview> = {}): HumanReview {
  return { groupId: GROUP, taskId: TASK, state: "ready", intendedCount: 3, eligibleCount: 2, unavailableCount: 1,
    coverage: [], collectionId: TASK, roundNumber: 1, presentationId: null, revision: 0, revealed: false,
    canReview: true, candidates: [], decision: null, ...overrides };
}

/** Pick the review entry of the run row with a fresh query cache. */
function pick(run = reviewedRun()) {
  return pickRunReview(new QueryClient({ defaultOptions: { queries: { retry: false } } }), run);
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(fetchRunHumanReview).mockResolvedValue(entry());
  vi.mocked(openHumanReview).mockResolvedValue(entry({ presentationId: JOB }));
});

it("opens the task's round from a run someone else launched, and follows the round its reader opens", async () => {
  await pick();
  expect(await screen.findByRole("dialog", { name: "Review Article" })).toBeInTheDocument();
  expect(fetchRunHumanReview).toHaveBeenCalledWith(JOB);
  expect(openHumanReview).toHaveBeenCalledWith(GROUP, TASK);
  expect(screen.getByText(/^Round 1 · runs across run groups/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Open next round" }));
  expect(await screen.findByText(/^Round 2 · runs across run groups/)).toBeInTheDocument();
});

it("reopens a saved review without creating another presentation", async () => {
  vi.mocked(fetchRunHumanReview).mockResolvedValue(entry({ presentationId: JOB, revision: 1 }));
  await pick();
  expect(await screen.findByRole("dialog", { name: "Review Article" })).toBeInTheDocument();
  expect(openHumanReview).not.toHaveBeenCalled();
});

it.each([
  ["awaiting_preparation", 0, "Preparing documents · 0/3 eligible."],
  ["collecting_runs", 1, "Collecting runs · 1/3 eligible."],
  ["insufficient_eligible_outputs", 1, "Insufficient eligible outputs (1/3 eligible): at least two eligible outputs are required to vote."],
  ["unsupported", 0, "No review covers this run: its launch captured no review settings or ran repeat attempts."],
])("says why a %s task does not open", async (state, eligibleCount, notice) => {
  vi.mocked(fetchRunHumanReview).mockResolvedValue(entry({ state, eligibleCount, collectionId: null, roundNumber: null }));
  await pick();
  expect(await screen.findByRole("status")).toHaveTextContent(notice);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(openHumanReview).not.toHaveBeenCalled();
});

it("keeps a waiting notice current as the group's review events arrive", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.mocked(fetchRunHumanReview).mockResolvedValue(entry({ state: "collecting_runs", eligibleCount: 1, collectionId: null, roundNumber: null }));
  await pickRunReview(client, reviewedRun());
  expect(await screen.findByRole("status")).toHaveTextContent("Collecting runs · 1/3 eligible.");
  expect(useHumanReviewEvents).toHaveBeenLastCalledWith(GROUP, true);
  vi.mocked(fetchRunHumanReview).mockResolvedValue(entry());
  await act(() => client.invalidateQueries({ queryKey: humanReviewKeys.group("reviewer", GROUP) }));
  expect(await screen.findByRole("status")).toHaveTextContent("Ready to review: choose Review task outputs to open it.");
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("keeps View readers on retained Outputs, even with a review saved under Edit", async () => {
  vi.mocked(fetchRunHumanReview).mockResolvedValue(entry({ canReview: false, presentationId: JOB, revision: 1 }));
  await pick();
  expect(await screen.findByRole("status")).toHaveTextContent(/View access is read-only/);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(openHumanReview).not.toHaveBeenCalled();
});

it("says so when the run belongs to no run group", async () => {
  vi.mocked(fetchRunHumanReview).mockRejectedValue(new ApiRequestError("this run belongs to no run group", 404));
  await pick();
  expect(await screen.findByRole("status")).toHaveTextContent("this run belongs to no run group");
});

it.each([
  ["a run with no task", { taskId: null }],
  ["a run still going", { status: "running" as const }],
])("offers no review on %s", (_, overrides) => {
  renderRunMenu(new QueryClient(), reviewedRun(overrides));
  expect(screen.queryByRole("button", { name: `Actions for run ${JOB.slice(0, 8)}` })).toBeNull();
});
