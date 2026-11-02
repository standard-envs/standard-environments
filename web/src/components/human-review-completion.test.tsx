import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import {
  fetchHumanReview, fetchHumanReviewDocument, fetchRunHumanReview, humanReviewKeys,
  openHumanReview, saveHumanReview, type HumanReview,
} from "@/data/human-reviews-client";
import { GROUP, TASK, pickRunReview } from "./human-review-run.test-support";

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "reviewer" }, capabilities: { canWrite: true, isAdmin: false } }),
}));
vi.mock("@/lib/use-human-review-events", () => ({ useHumanReviewEvents: () => false }));
vi.mock("@/data/human-reviews-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/human-reviews-client")>(),
  fetchRunHumanReview: vi.fn(), fetchHumanReview: vi.fn(),
  fetchHumanReviewDocument: vi.fn(), openHumanReview: vi.fn(), saveHumanReview: vi.fn(),
}));
const CANDIDATE = "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";

it("keeps a closed reader closed when its successful save completes", async () => {
  const opened: HumanReview = {
    groupId: GROUP, taskId: TASK, state: "ready", intendedCount: 2, eligibleCount: 2,
    unavailableCount: 0, coverage: [], collectionId: GROUP, roundNumber: 1, presentationId: TASK, revision: 0,
    revealed: false, canReview: true,
    candidates: [{ candidateId: CANDIDATE, label: "A", taskId: TASK, version: 1, notices: [], identity: null }], decision: null,
  };
  const saved: HumanReview = { ...opened, revealed: true, revision: 1, decision: {
    revision: 1, outcome: "skip", selectedCandidateIds: [], notes: "Keep the successful save",
    shownTaskIds: [], createdAt: "2026-10-31T15:00:00Z",
  } };
  let complete!: (review: HumanReview) => void;
  const pending = new Promise<HumanReview>((resolve) => { complete = resolve; });
  vi.mocked(saveHumanReview).mockReturnValue(pending);
  vi.mocked(openHumanReview).mockResolvedValue(opened);
  vi.mocked(fetchHumanReview).mockResolvedValue(opened);
  vi.mocked(fetchHumanReviewDocument).mockResolvedValue("<!doctype html><p>Complete output</p>");
  vi.mocked(fetchRunHumanReview).mockResolvedValue({ ...opened, presentationId: null, candidates: [] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await pickRunReview(client);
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
  await waitFor(() => expect(client.getQueryData(humanReviewKeys.task("reviewer", GROUP, TASK))).toBeUndefined());
});
