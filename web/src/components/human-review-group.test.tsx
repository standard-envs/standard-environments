import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, expect, it, vi } from "vitest";
import { fetchGroupHumanReviews, openHumanReview, type HumanReview } from "@/data/human-reviews-client";
import { HumanReviewGroup } from "./human-review-group";

vi.mock("@/lib/use-human-review-events", () => ({ useHumanReviewEvents: vi.fn() }));
vi.mock("@/data/human-reviews-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/human-reviews-client")>(),
  fetchGroupHumanReviews: vi.fn(), openHumanReview: vi.fn(),
}));
vi.mock("./human-review-reader", () => ({
  /** Keep this test on group membership and access; the button stands in for a reader opening round 2. */
  HumanReviewReader: ({ initialReview, onSaved }: { initialReview: HumanReview; onSaved: (next: HumanReview) => void }) => <>
    <p>Frozen reader</p>
    <button type="button" onClick={() => onSaved({ ...initialReview, roundNumber: 2,
      collectionId: "0d7cbb6c-7b9e-4c4e-9c55-2f0f1a2b3c4d", presentationId: "5e8d2a91-3b4c-4d5e-8f60-718293a4b5c6" })}>Open next round</button>
  </>,
}));
const GROUP = "63e9790c-66c5-489b-90de-09fe18ed07fa";
const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const SECOND = "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";

/** Provide the API's batched readiness projection, including a failed intended slot. */
function ready(canReview = true) {
  return { groupId: GROUP, canReview, tasks: [
    { taskId: TASK, supported: true, state: "ready", reviewed: true, roundNumber: 1, intendedCount: 3,
      eligibleCount: 2, unavailableCount: 1, coverage: [{ state: "unavailable", reason: "Run failed", count: 1 }] },
    { taskId: SECOND, supported: true, state: "collecting_runs", reviewed: false, roundNumber: null, intendedCount: 3,
      eligibleCount: 0, unavailableCount: 0, coverage: [] },
  ] };
}

/** Render the nested group capability with a fresh query cache. */
function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><HumanReviewGroup groupId={GROUP} devUserId="reviewer"
    taskNames={new Map([[TASK, "Article"], [SECOND, "Landing"]])} /></QueryClientProvider>);
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(fetchGroupHumanReviews).mockResolvedValue(ready());
});

it("shows review coverage beneath its group with one batched read and explains cross-group rounds", async () => {
  show();
  await screen.findByText("Review outputs · 1 reviewed / 2 tasks");
  fireEvent.click(screen.getByText("Review outputs · 1 reviewed / 2 tasks"));
  expect(screen.getByText(/1 remaining · 2 eligible \/ 6 intended outputs · 1 unavailable/)).toBeInTheDocument();
  expect(screen.getByText(/across its versions and the run groups that share its review/)).toBeInTheDocument();
  expect(screen.getByText(/round 1/)).toBeInTheDocument();
  expect(screen.getByText("1 unavailable: Run failed")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Review task outputs" })).toBeDisabled();
  expect(fetchGroupHumanReviews).toHaveBeenCalledOnce();
  expect(openHumanReview).not.toHaveBeenCalled();
});

it("waits for the worker to prepare a settled task instead of offering to open it", async () => {
  vi.mocked(fetchGroupHumanReviews).mockResolvedValue({ groupId: GROUP, canReview: true, tasks: [
    { taskId: TASK, supported: true, state: "awaiting_preparation", reviewed: false, roundNumber: null, intendedCount: 3,
      eligibleCount: 0, unavailableCount: 0, coverage: [] },
  ] });
  show(); fireEvent.click(await screen.findByText("Review outputs · 0 reviewed / 1 tasks"));
  expect(screen.getByText(/Preparing documents/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Review task outputs" })).toBeDisabled();
});

it("keeps read-only group viewers on retained Outputs rather than creating a presentation", async () => {
  vi.mocked(fetchGroupHumanReviews).mockResolvedValue(ready(false));
  show(); fireEvent.click(await screen.findByText("Review outputs · 1 reviewed / 2 tasks"));
  expect(screen.getByText(/View access is read-only/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Open saved review" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Open saved review" }));
  expect(openHumanReview).not.toHaveBeenCalled();
});

it("moves the dialog header to the round its reader opens", async () => {
  vi.mocked(openHumanReview).mockResolvedValue({ groupId: GROUP, taskId: TASK, state: "ready", intendedCount: 3,
    eligibleCount: 2, unavailableCount: 1, coverage: [], collectionId: TASK, roundNumber: 1, presentationId: TASK,
    revision: 1, revealed: true, canReview: true, candidates: [], decision: null });
  show(); fireEvent.click(await screen.findByText("Review outputs · 1 reviewed / 2 tasks"));
  fireEvent.click(screen.getByRole("button", { name: "Open saved review" }));
  expect(await screen.findByText(/^Round 1 · runs across run groups/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Open next round" }));
  expect(await screen.findByText(/^Round 2 · runs across run groups/)).toBeInTheDocument();
});
