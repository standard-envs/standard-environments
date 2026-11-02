import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient } from "@tanstack/react-query";
import { beforeEach, expect, it, vi } from "vitest";
import { ApiRequestError } from "@/data/client";
import { fetchHumanReview, fetchHumanReviewDocument, fetchRunHumanReview, type HumanReview } from "@/data/human-reviews-client";
import { GROUP, TASK, pickRunReview } from "./human-review-run.test-support";

const sync = vi.hoisted(() => ({
  listener: undefined as undefined | ((value: { groupId: string; revision: number }, type: string) => void),
  materialize: vi.fn(),
}));
vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "reviewer" }, capabilities: { canWrite: true, isAdmin: false } }),
}));
vi.mock("@/lib/zero-reads", () => ({
  useZeroReadClient: () => sync,
  zeroReadQueries: { runGroups: { reviewEvents: (input: unknown) => input } },
}));
vi.mock("@/data/human-reviews-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/human-reviews-client")>(),
  fetchRunHumanReview: vi.fn(), fetchHumanReview: vi.fn(), fetchHumanReviewDocument: vi.fn(), openHumanReview: vi.fn(),
}));
const SECOND = "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";

/** Keep a saved personal presentation independent from its changing write capability. */
function review(canReview = true): HumanReview {
  return { groupId: GROUP, taskId: TASK, state: "ready", intendedCount: 2, eligibleCount: 2,
    unavailableCount: 0, coverage: [], collectionId: GROUP, roundNumber: 1, presentationId: TASK, revision: 1, revealed: true, canReview,
    candidates: [{ candidateId: SECOND, label: "A", taskId: TASK, version: 1, notices: [], identity: null }],
    decision: { revision: 1, outcome: "skip", selectedCandidateIds: [], notes: "Saved notes", shownTaskIds: [], createdAt: "2026-10-30T12:00:00Z" } };
}

/** Open the production run menu/dialog/reader flow with an event-backed private cache. */
async function open() {
  await pickRunReview(new QueryClient({ defaultOptions: { queries: { retry: false } } }));
  await screen.findByRole("dialog", { name: "Review Article" });
  return screen.findByTitle("Candidate A revised document");
}

beforeEach(() => {
  vi.clearAllMocks(); sync.listener = undefined;
  sync.materialize.mockImplementation(() => ({
    addListener: (listener: typeof sync.listener) => { sync.listener = listener; return () => {}; }, destroy: () => {},
  }));
  vi.mocked(fetchRunHumanReview).mockResolvedValue(review());
  vi.mocked(fetchHumanReview).mockResolvedValue(review());
  vi.mocked(fetchHumanReviewDocument).mockResolvedValue("<p>Complete retained document</p>");
});

it.each(["Edit changed to View", "benchmark archived"])("updates an open reader after %s without discarding local work", async () => {
  const frame = await open();
  fireEvent.click(screen.getByRole("checkbox", { name: "Candidate A" }));
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: "Unsaved editorial notes" } });
  vi.mocked(fetchHumanReview).mockResolvedValue(review(false));
  await act(async () => { sync.listener?.({ groupId: GROUP, revision: 2 }, "complete"); });
  await screen.findByText(/View access: documents are read-only/);
  expect(screen.getByTitle("Candidate A revised document")).toBe(frame);
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Unsaved editorial notes");
  expect(screen.getByRole("checkbox", { name: "Candidate A" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Candidate A" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Save updated decision" })).toBeDisabled();
  expect(fetchHumanReview).toHaveBeenCalledWith(GROUP, TASK, expect.any(AbortSignal));
});

it("closes a deleted task's documents and controls when its event arrives", async () => {
  await open();
  vi.mocked(fetchHumanReview).mockRejectedValue(new ApiRequestError("Task was removed", 404));
  await act(async () => { sync.listener?.({ groupId: GROUP, revision: 2 }, "complete"); });
  await screen.findByText(/Access to this review is no longer available/);
  expect(screen.queryByTitle("Candidate A revised document")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Close review" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});
