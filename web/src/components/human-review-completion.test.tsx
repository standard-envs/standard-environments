import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import {
  fetchGroupHumanReviews, fetchHumanReview, fetchHumanReviewDocument, humanReviewKeys,
  openHumanReview, saveHumanReview, type HumanReview,
} from "@/data/human-reviews-client";
import { HumanReviewGroup } from "./human-review-group";

vi.mock("@/lib/use-human-review-events", () => ({ useHumanReviewEvents: () => false }));
vi.mock("@/data/human-reviews-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/human-reviews-client")>(),
  fetchGroupHumanReviews: vi.fn(), fetchHumanReview: vi.fn(),
  fetchHumanReviewDocument: vi.fn(), openHumanReview: vi.fn(), saveHumanReview: vi.fn(),
}));
const GROUP = "63e9790c-66c5-489b-90de-09fe18ed07fa";
const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const CANDIDATE = "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";

it("keeps a closed group reader closed when its successful save completes", async () => {
  const opened: HumanReview = {
    groupId: GROUP, taskId: TASK, state: "ready", intendedCount: 2, eligibleCount: 2,
    unavailableCount: 0, coverage: [], collectionId: GROUP, rendererPolicyVersion: "fixture-v5",
    isCurrentPolicy: true, previouslyRevealed: false, presentationId: TASK, revision: 0,
    revealed: false, canReview: true,
    candidates: [{ candidateId: CANDIDATE, label: "A", notices: [], identity: null }], decision: null,
  };
  const saved: HumanReview = { ...opened, revealed: true, revision: 1, decision: {
    revision: 1, outcome: "skip", selectedCandidateIds: [], notes: "Keep the successful save",
    createdAt: "2026-10-31T15:00:00Z",
  } };
  let complete!: (review: HumanReview) => void;
  const pending = new Promise<HumanReview>((resolve) => { complete = resolve; });
  vi.mocked(saveHumanReview).mockReturnValue(pending);
  vi.mocked(openHumanReview).mockResolvedValue(opened);
  vi.mocked(fetchHumanReview).mockResolvedValue(opened);
  vi.mocked(fetchHumanReviewDocument).mockResolvedValue("<!doctype html><p>Complete output</p>");
  vi.mocked(fetchGroupHumanReviews).mockResolvedValue({ groupId: GROUP, canReview: true, tasks: [{
    taskId: TASK, supported: true, state: "ready", reviewed: false, intendedCount: 2,
    eligibleCount: 2, unavailableCount: 0, coverage: [],
  }] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><HumanReviewGroup groupId={GROUP} devUserId="reviewer"
    taskNames={new Map([[TASK, "Article"]])} /></QueryClientProvider>);
  fireEvent.click(await screen.findByText("Review outputs · 0 reviewed / 1 tasks"));
  fireEvent.click(screen.getByRole("button", { name: "Review task outputs" }));
  await screen.findByRole("dialog", { name: "Review Article" });
  fireEvent.click(screen.getByLabelText("Skip"));
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: saved.decision!.notes } });
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  await waitFor(() => expect(saveHumanReview).toHaveBeenCalledOnce());
  const saveMutation = client.getMutationCache().getAll().at(-1)!;
  fireEvent.click(screen.getByRole("button", { name: "Close review" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  await act(async () => { complete(saved); await pending; });
  await waitFor(() => expect(saveMutation.state.status).toBe("success"));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(saveHumanReview).toHaveBeenCalledOnce();
  await waitFor(() => expect(fetchGroupHumanReviews).toHaveBeenCalledTimes(3));
  await waitFor(() => expect(client.getQueryData(humanReviewKeys.task("reviewer", GROUP, TASK))).toBeUndefined());
});
