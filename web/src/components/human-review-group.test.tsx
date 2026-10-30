import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, expect, it, vi } from "vitest";
import { fetchGroupHumanReviews, openHumanReview } from "@/data/human-reviews-client";
import { useHumanReviewEvents } from "@/lib/use-human-review-events";
import { HumanReviewGroup } from "./human-review-group";

vi.mock("@/lib/use-human-review-events", () => ({ useHumanReviewEvents: vi.fn() }));
vi.mock("@/data/human-reviews-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/human-reviews-client")>(),
  fetchGroupHumanReviews: vi.fn(), openHumanReview: vi.fn(),
}));
vi.mock("./human-review-reader", () => ({
  /** Keep this test focused on group membership and access transitions. */
  HumanReviewReader: () => <p>Frozen reader</p>,
}));
const GROUP = "63e9790c-66c5-489b-90de-09fe18ed07fa";
const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const SECOND = "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";

/** Provide the API's batched readiness projection, including a failed intended slot. */
function ready(canReview = true) {
  return { groupId: GROUP, canReview, tasks: [
    { taskId: TASK, supported: true, state: "ready", reviewed: true, intendedCount: 3,
      eligibleCount: 2, unavailableCount: 1, coverage: [{ state: "unavailable", reason: "Run failed", count: 1 }] },
    { taskId: SECOND, supported: true, state: "collecting_runs", reviewed: false, intendedCount: 3,
      eligibleCount: 0, unavailableCount: 0, coverage: [] },
  ] };
}

/** Render the nested group capability with a fresh query cache. */
function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Create a new element so hook state is re-evaluated on a simulated access event. */
  const component = () => <QueryClientProvider client={client}><HumanReviewGroup groupId={GROUP} devUserId="reviewer"
    taskNames={new Map([[TASK, "Article"], [SECOND, "Landing"]])} /></QueryClientProvider>;
  return { ...render(component()), component, client };
}

beforeEach(() => {
  vi.clearAllMocks(); vi.mocked(useHumanReviewEvents).mockReturnValue(false);
  vi.mocked(fetchGroupHumanReviews).mockResolvedValue(ready());
});

it("shows review coverage beneath its group with one batched read and a new-group refinement instruction", async () => {
  show();
  await screen.findByText("Review outputs · 1 reviewed / 2 tasks");
  fireEvent.click(screen.getByText("Review outputs · 1 reviewed / 2 tasks"));
  expect(screen.getByText(/1 remaining · 2 eligible \/ 6 intended outputs · 1 unavailable/)).toBeInTheDocument();
  expect(screen.getByText(/create a new group/)).toBeInTheDocument();
  expect(screen.getByText("1 unavailable: Run failed")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Review task outputs" })).toBeDisabled();
  expect(fetchGroupHumanReviews).toHaveBeenCalledOnce();
  expect(openHumanReview).not.toHaveBeenCalled();
});

it("keeps read-only group viewers on retained Outputs rather than creating a presentation", async () => {
  vi.mocked(fetchGroupHumanReviews).mockResolvedValue(ready(false));
  show(); fireEvent.click(await screen.findByText("Review outputs · 1 reviewed / 2 tasks"));
  expect(screen.getByText(/View access is read-only/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Open saved review" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Open saved review" }));
  expect(openHumanReview).not.toHaveBeenCalled();
});

it("closes an open reader when the authorized group event revokes access", async () => {
  vi.mocked(openHumanReview).mockResolvedValue({ groupId: GROUP, taskId: TASK, state: "ready", intendedCount: 3,
    eligibleCount: 2, unavailableCount: 1, coverage: [], collectionId: GROUP, rendererPolicyVersion: "html-revision-passive-v2", isCurrentPolicy: true, previouslyRevealed: false, presentationId: TASK, revision: 1,
    revealed: true, canReview: true, candidates: [], decision: null });
  const view = show(); fireEvent.click(await screen.findByText("Review outputs · 1 reviewed / 2 tasks"));
  fireEvent.click(screen.getByRole("button", { name: "Open saved review" }));
  await screen.findByRole("dialog", { name: "Review Article" });
  vi.mocked(useHumanReviewEvents).mockReturnValue(true);
  view.rerender(view.component());
  expect(screen.queryByText("Frozen reader")).toBeNull();
  expect(screen.getByRole("alert")).toHaveTextContent("Access to this group is no longer available.");
  await waitFor(() => expect(fetchGroupHumanReviews).toHaveBeenCalledTimes(2));
});
