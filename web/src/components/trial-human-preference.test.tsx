import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { fetchJob, type PlatformJob } from "@/data/client";
import { fetchRunHumanReview, fetchTrialHumanReview, humanReviewKeys, type TrialHumanReview } from "@/data/human-reviews-client";
import { fetchPersonNames } from "@/data/person-names-client";
import { answerNames } from "@/data/person-names.test-support";

import { TrialHumanPreference } from "./trial-human-preference";

vi.mock("@/lib/identity", /** The real identity module, with only the signed-in reviewer replaced. */ async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/identity")>(),
  useIdentity: () => ({ identity: { userId: "reviewer" }, capabilities: { canWrite: true, isAdmin: false } }),
}));
vi.mock("@/data/person-names-client", /** The names request has its own fetch-level test; each test answers for the ids asked. */ () => ({ fetchPersonNames: vi.fn() }));
vi.mock("@/lib/use-human-review-events", () => ({ useHumanReviewEvents: vi.fn() }));
vi.mock("@/data/client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/client")>(), fetchJob: vi.fn(),
}));
vi.mock("@/data/human-reviews-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/human-reviews-client")>(),
  fetchTrialHumanReview: vi.fn(), fetchRunHumanReview: vi.fn(),
}));

const TRIAL = "9b9bf1e3-0a41-4024-8a9a-c4f31aa1fa89";
const JOB = "568e9398-0129-4bc5-bdbe-1dcd51233d63";
const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const PICKED = { trial_id: TRIAL, agent: "grok-build", agent_version: "1.0.70", model: "grok-4.7" };

/** `GET /trials/{id}/human-review` as routers/trials.py `get_trial_human_review` writes it. */
function read(overrides: Partial<TrialHumanReview> = {}): TrialHumanReview {
  return {
    trial_id: TRIAL, job_id: JOB, readable_job_id: JOB,
    human_preference: { machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 1, decided_count: 2, leading: true },
    decisions: [
      { reviewer_id: "dev-admin", round_number: 1, label: "C", outcome: "favorite", chosen: true, saved_at: "2026-11-02T22:58:51.259917Z", chosen_runs: [PICKED] },
      { reviewer_id: "dev-reviewer", round_number: 1, label: "A", outcome: "none", chosen: false, saved_at: "2026-11-02T23:10:00Z", chosen_runs: [] },
    ],
    leaders: [{ ...PICKED, preferred_count: 1, decided_count: 2 }],
    ...overrides,
  };
}

/** A finished `PlatformJob` shaped as `fetchJob` returns it for *id*. */
function platformJob(id: string): PlatformJob {
  return {
    id,
    taskId: TASK,
    submittedAt: "2026-11-02T22:50:00Z",
    kind: "harbor_run",
    status: "succeeded",
    environment: "docker",
    cancelRequestedAt: null,
    estimatedUsd: null,
    trialIds: [TRIAL],
    liveTrialIds: [],
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  // The section reads only a job's status, to offer the review once it finished.
  vi.mocked(fetchJob).mockResolvedValue(platformJob(JOB));
  vi.mocked(fetchRunHumanReview).mockRejectedValue(new Error("Review is not ready"));
  vi.mocked(fetchPersonNames).mockImplementation(answerNames(new Map([
    ["dev-admin", { name: "Dev Admin", role: "admin" }],
    ["dev-reviewer", { name: null, role: "contributor" }],
  ])));
});

/** Render the trial page's preference section, for a trial read declaring *role*. */
function mount(
  role: "task_score" | "execution_integrity" = "execution_integrity",
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  reviewEnabled = true,
) {
  render(
    <QueryClientProvider client={client}>
      <TrialHumanPreference trialId={TRIAL} role={role} reviewEnabled={reviewEnabled} taskId={TASK} taskName="editorial-skills" devUserId="reviewer" />
    </QueryClientProvider>,
  );
}

it("lists every reviewer's decision by name, never by account id, and opens its review", async () => {
  vi.mocked(fetchTrialHumanReview).mockResolvedValue(read());
  mount();
  const section = await screen.findByRole("region", { name: "Human preference" });
  expect(section).toHaveAttribute("id", "human-preference");
  expect(within(section).getByText("Preferred 1 of 2 · Leading")).toBeInTheDocument();
  const [, favorite, none] = within(section).getAllByRole("row");
  await vi.waitFor(() => expect(favorite).toHaveTextContent("Dev Adminadmin1Candidate CFavorite"));
  expect(none).toHaveTextContent("Unnamedcontributor1Candidate ANone acceptable");
  expect(section).not.toHaveTextContent(/dev-admin|dev-reviewer/);

  fireEvent.click(await within(section).findByRole("button", { name: "Review task outputs" }));
  await vi.waitFor(() => expect(fetchRunHumanReview).toHaveBeenCalledWith(JOB));
});

it("says no decision is saved yet while the review is still open", async () => {
  vi.mocked(fetchTrialHumanReview).mockResolvedValue(read({
    human_preference: { machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 0, decided_count: 0, leading: false }, decisions: [], leaders: [],
  }));
  mount();
  const section = await screen.findByRole("region", { name: "Human preference" });
  expect(within(section).getByText("Awaiting review")).toBeInTheDocument();
  expect(within(section).getByText("No decisions saved yet.")).toBeInTheDocument();
});

it("adds nothing for a run no round will judge, and asks the API nothing for it", async () => {
  // The trial read's `review_enabled` is false for an opted-out launch and a failed or cancelled run.
  vi.mocked(fetchTrialHumanReview).mockRejectedValue(new Error("not reached"));
  mount("execution_integrity", undefined, false);
  await act(async () => {});
  expect(screen.queryByRole("region", { name: "Human preference" })).toBeNull();
  expect(screen.queryByText("Awaiting review")).toBeNull();
  expect(fetchTrialHumanReview).not.toHaveBeenCalled();
});

it("adds nothing when the decisions read says no review is coming", async () => {
  // A page opened before the run settled can hold an older trial read; the decisions read is current.
  vi.mocked(fetchTrialHumanReview).mockResolvedValue(read({
    human_preference: { machine_result_role: "execution_integrity", review_enabled: false, preferred_count: 0, decided_count: 0, leading: false }, decisions: [], leaders: [],
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  mount("execution_integrity", client);
  await vi.waitFor(() => expect(client.getQueryState(humanReviewKeys.trial("reviewer", TRIAL))?.status).toBe("success"));
  await act(async () => {});
  expect(screen.queryByRole("region", { name: "Human preference" })).toBeNull();
});

it("adds nothing to a task-score trial, and asks the API nothing for it", async () => {
  vi.mocked(fetchTrialHumanReview).mockRejectedValue(new Error("not reached"));
  mount("task_score");
  await Promise.resolve();
  expect(screen.queryByRole("region", { name: "Human preference" })).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(fetchTrialHumanReview).not.toHaveBeenCalled();
  expect(fetchJob).not.toHaveBeenCalled();
});

it.each([null, undefined])(
  "keeps saved decisions without calling fetchJob when readable_job_id is %s",
  async (readableJobId) => {
    const regradeJob = "8eb226c1-6686-4e9b-b702-ee3592099dfc";
    const payload = read({ job_id: regradeJob, readable_job_id: readableJobId });
    if (readableJobId === undefined) delete payload.readable_job_id;
    vi.mocked(fetchTrialHumanReview).mockResolvedValue(payload);
    const { createQueryClient } = await import("@/lib/query-client");
    const client = createQueryClient();
    mount("execution_integrity", client);
    const section = await screen.findByRole("region", { name: "Human preference" });
    expect(within(section).getByText("Preferred 1 of 2 · Leading")).toBeInTheDocument();
    expect(within(section).queryByRole("button", { name: "Review task outputs" })).toBeNull();
    expect(fetchJob).not.toHaveBeenCalled();
  },
);

it("opens regrade review when readable_job_id grants the graded run job and retires on withdrawal", async () => {
  const regradeJob = "8eb226c1-6686-4e9b-b702-ee3592099dfc";
  vi.mocked(fetchTrialHumanReview).mockResolvedValue(
    read({ job_id: regradeJob, readable_job_id: regradeJob }),
  );
  vi.mocked(fetchJob).mockResolvedValue(platformJob(regradeJob));
  const { createQueryClient } = await import("@/lib/query-client");
  const client = createQueryClient();
  mount("execution_integrity", client);
  const section = await screen.findByRole("region", { name: "Human preference" });
  const openButton = await within(section).findByRole("button", { name: "Review task outputs" });
  expect(openButton).toBeInTheDocument();
  expect(fetchJob).toHaveBeenCalledWith(regradeJob);
  fireEvent.click(openButton);
  await vi.waitFor(() => expect(fetchRunHumanReview).toHaveBeenCalledWith(regradeJob));

  vi.mocked(fetchTrialHumanReview).mockResolvedValue(
    read({ job_id: regradeJob, readable_job_id: null }),
  );
  await act(async () => {
    await client.invalidateQueries({ queryKey: humanReviewKeys.trial("reviewer", TRIAL), exact: true });
  });
  await vi.waitFor(() => {
    expect(within(section).queryByRole("button", { name: "Review task outputs" })).toBeNull();
  });
  expect(within(section).getByText("Preferred 1 of 2 · Leading")).toBeInTheDocument();
});
