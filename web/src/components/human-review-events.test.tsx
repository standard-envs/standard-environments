import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, expect, it, vi } from "vitest";
import { ApiRequestError } from "@/data/client";
import { fetchGroupHumanReviews, fetchHumanReview, fetchHumanReviewDocument, openHumanReview, type HumanReview } from "@/data/human-reviews-client";
import { HumanReviewGroup } from "./human-review-group";

const sync = vi.hoisted(() => ({
  listener: undefined as undefined | ((value: { groupId: string; revision: number }, type: string) => void),
  materialize: vi.fn(),
}));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "reviewer" } }) }));
vi.mock("@/lib/zero-reads", () => ({
  useZeroReadClient: () => sync,
  zeroReadQueries: { runGroups: { reviewEvents: (input: unknown) => input } },
}));
vi.mock("@/data/human-reviews-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/human-reviews-client")>(),
  fetchGroupHumanReviews: vi.fn(), fetchHumanReview: vi.fn(), fetchHumanReviewDocument: vi.fn(), openHumanReview: vi.fn(),
}));
const GROUP = "63e9790c-66c5-489b-90de-09fe18ed07fa";
const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const SECOND = "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";

/** Keep a saved personal presentation independent from its changing write capability. */
function review(canReview = true): HumanReview {
  return { groupId: GROUP, taskId: TASK, state: "ready", intendedCount: 2, eligibleCount: 2,
    unavailableCount: 0, coverage: [], collectionId: GROUP, rendererPolicyVersion: "current", isCurrentPolicy: true,
    previouslyRevealed: false, presentationId: TASK, revision: 1, revealed: true, canReview,
    candidates: [{ candidateId: SECOND, label: "A", notices: [], identity: null }],
    decision: { revision: 1, outcome: "skip", selectedCandidateIds: [], notes: "Saved notes", createdAt: "2026-10-30T12:00:00Z" } };
}

/** Project both a removable reviewed task and a remaining sibling in one read. */
function ready(canReview = true) {
  return { groupId: GROUP, canReview, tasks: [TASK, SECOND].map((taskId) => ({ taskId, supported: true,
    state: "ready", reviewed: taskId === TASK, intendedCount: 2, eligibleCount: 2, unavailableCount: 0, coverage: [] })) };
}

/** Open the production group/dialog/reader flow with an event-backed private cache. */
async function open() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><HumanReviewGroup groupId={GROUP} devUserId="reviewer"
    taskNames={new Map([[TASK, "Article"], [SECOND, "Landing"]])} /></QueryClientProvider>);
  fireEvent.click(await screen.findByText("Review outputs · 1 reviewed / 2 tasks"));
  fireEvent.click(screen.getByRole("button", { name: "Open saved review" }));
  await screen.findByRole("dialog", { name: "Review Article" });
  return screen.findByTitle("Candidate A revised document");
}

beforeEach(() => {
  vi.clearAllMocks(); sync.listener = undefined;
  sync.materialize.mockImplementation(() => ({
    addListener: (listener: typeof sync.listener) => { sync.listener = listener; return () => {}; }, destroy: () => {},
  }));
  vi.mocked(fetchGroupHumanReviews).mockResolvedValue(ready());
  vi.mocked(openHumanReview).mockResolvedValue(review());
  vi.mocked(fetchHumanReview).mockResolvedValue(review());
  vi.mocked(fetchHumanReviewDocument).mockResolvedValue("<p>Complete retained document</p>");
});

it.each(["Edit changed to View", "benchmark archived"])("updates an open reader after %s without discarding local work", async () => {
  const frame = await open();
  fireEvent.click(screen.getByRole("checkbox", { name: "Candidate A" }));
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: "Unsaved editorial notes" } });
  vi.mocked(fetchGroupHumanReviews).mockResolvedValue(ready(false));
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

it("removes a deleted reviewed task and closes its reader while keeping the sibling", async () => {
  await open();
  const remaining = ready(); remaining.tasks = remaining.tasks.filter((task) => task.taskId !== TASK);
  vi.mocked(fetchGroupHumanReviews).mockResolvedValue(remaining);
  vi.mocked(fetchHumanReview).mockRejectedValue(new ApiRequestError("Task was removed", 404));
  await act(async () => { sync.listener?.({ groupId: GROUP, revision: 2 }, "complete"); });
  await screen.findByText("Review outputs · 0 reviewed / 1 tasks");
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(screen.queryByRole("link", { name: "Article" })).toBeNull();
  expect(screen.getByRole("link", { name: "Landing" })).toBeInTheDocument();
});
