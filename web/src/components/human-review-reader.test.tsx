import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { defaultScheduler, notifyManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, expect, it, onTestFinished, vi } from "vitest";
import { ApiRequestError } from "@/data/client";
import { fetchHumanReview, fetchHumanReviewHistory, fetchHumanReviewCandidateEvidence, fetchHumanReviewDocument,
  fetchHumanReviewEvidence, humanReviewKeys, openHumanReview, saveHumanReview, type HumanReview } from "@/data/human-reviews-client";
import { HumanReviewReader } from "./human-review-reader";

vi.mock("@/data/human-reviews-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/human-reviews-client")>(),
  fetchHumanReview: vi.fn(), fetchHumanReviewHistory: vi.fn(), fetchHumanReviewDocument: vi.fn(), fetchHumanReviewCandidateEvidence: vi.fn(),
  fetchHumanReviewEvidence: vi.fn(), openHumanReview: vi.fn(), saveHumanReview: vi.fn(),
}));
const GROUP = "63e9790c-66c5-489b-90de-09fe18ed07fa";
const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const IDS = ["3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10", "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10", "5990fc52-2a51-4a02-9a8a-0b4f4f3e2c10"];

/** Provide three frozen candidates whose labels are assigned by the server. */
function review(overrides: Partial<HumanReview> = {}): HumanReview {
  return { groupId: GROUP, taskId: TASK, state: "ready", intendedCount: 3, eligibleCount: 3,
    unavailableCount: 0, coverage: [], collectionId: GROUP, rendererPolicyVersion: "html-revision-passive-v2", isCurrentPolicy: true, previouslyRevealed: false, presentationId: GROUP, revision: 0, revealed: false, canReview: true,
    candidates: IDS.map((candidateId, index) => ({ candidateId, label: ["C", "A", "B"][index], notices: [],
      identity: { trial_id: candidateId, job_id: GROUP, slot_id: candidateId, attempt_number: 1,
        configuration: { harness: "codex", harness_version: "0.147.0", model_name: "secret-model", model_provider: "openai",
          resolved_model_name: "secret-model", evaluation_config: { reasoning_effort: "high", judge: { model: "secret-judge" } },
          evaluation_config_digest: `sha256:${"e".repeat(64)}`, launch_agent: { model: "secret-model", provider_options: { nested: ["private", "configuration"] } } },
        configuration_digest: `sha256:abcdef0123456789abcdef${index}`, evidence: { artifact_sha256: `sha256:${"f".repeat(64)}` } } })), decision: null, ...overrides };
}

/** Render with an isolated private query cache and no query retries. */
function show(initialReview = review()) {
  const onSaved = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const result = render(<QueryClientProvider client={client}>
    <HumanReviewReader initialReview={initialReview} devUserId="reviewer" onSaved={onSaved} onClose={vi.fn()} />
  </QueryClientProvider>);
  return { ...result, onSaved, client };
}

/** Hold observer notifications until a test delivers the current batch inside act. */
function queueReviewNotifications() {
  const callbacks: Array<() => void> = [];
  notifyManager.setScheduler((callback) => callbacks.push(callback));
  onTestFinished(() => notifyManager.setScheduler(defaultScheduler));
  return () => {
    expect(callbacks).not.toHaveLength(0);
    notifyManager.setScheduler(defaultScheduler);
    act(() => { for (const callback of callbacks.splice(0)) callback(); });
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(fetchHumanReview).mockResolvedValue(review());
  vi.mocked(openHumanReview).mockResolvedValue(review());
  vi.mocked(fetchHumanReviewHistory).mockResolvedValue({ previouslyRevealed: false, presentations: [] });
  vi.mocked(fetchHumanReviewDocument).mockResolvedValue("<!doctype html><p>Whole document</p>");
});

it("keeps identities and explanations hidden before a vote and uses an opaque passive iframe", async () => {
  show();
  const frame = await screen.findByTitle("Candidate C revised document");
  expect(frame).toHaveAttribute("sandbox", "");
  expect(frame).toHaveAttribute("referrerpolicy", "no-referrer");
  expect(frame).toHaveAttribute("srcdoc", "<!doctype html><p>Whole document</p>");
  expect(screen.queryByText(/secret-model/)).toBeNull();
  expect(screen.queryByRole("button", { name: "Show explanations and provenance" })).toBeNull();
  expect(fetchHumanReviewCandidateEvidence).not.toHaveBeenCalled();
  expect(screen.getAllByRole("option").map((item) => item.textContent)).toEqual(["Candidate C", "Candidate A", "Candidate B"]);
  fireEvent.click(screen.getByRole("tab", { name: "Original" }));
  await waitFor(() => expect(fetchHumanReviewDocument).toHaveBeenCalledWith(GROUP, TASK, IDS[0], "original", expect.any(AbortSignal)));
  fireEvent.change(screen.getByLabelText("Candidate"), { target: { value: IDS[2] } });
  fireEvent.click(screen.getByRole("tab", { name: "Text redline" }));
  await waitFor(() => expect(fetchHumanReviewDocument).toHaveBeenCalledWith(GROUP, TASK, IDS[2], "redline", expect.any(AbortSignal)));
});

it("saves a tied subset and notes, then restores the saved revision and selection on reload", async () => {
  const saved = review({ revealed: true, revision: 1, decision: { revision: 1, outcome: "tie",
    selectedCandidateIds: IDS.slice(0, 2), notes: "Clearer introductions", createdAt: "2026-10-30T12:00:00Z" } });
  vi.mocked(saveHumanReview).mockResolvedValue(saved);
  const view = show();
  fireEvent.click(screen.getByRole("checkbox", { name: "Candidate C" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Candidate A" }));
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: "Clearer introductions" } });
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  await waitFor(() => expect(saveHumanReview).toHaveBeenCalledWith(GROUP, TASK, { presentationId: GROUP, expectedRevision: 0,
    idempotencyKey: expect.any(String), outcome: "tie", selectedCandidateIds: IDS.slice(0, 2), notes: "Clearer introductions" }));
  await screen.findByText("Saved tie · revision 1");
  expect(screen.getAllByText("Model: openai/secret-model")).toHaveLength(3);
  view.unmount(); show(saved);
  expect(screen.getByRole("checkbox", { name: "Candidate C" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Candidate A" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Candidate B" })).not.toBeChecked();
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Clearer introductions");
});

it("shows compact harness and model identity while keeping the complete identity in collapsed details", async () => {
  const saved = review({ revealed: true, revision: 1, decision: { revision: 1, outcome: "skip",
    selectedCandidateIds: [], notes: "Human editorial note", createdAt: "2026-10-30T12:00:00Z" } });
  show(saved);
  expect(await screen.findAllByText("Harness: codex (0.147.0)")).toHaveLength(3);
  expect(screen.getAllByText("Model: openai/secret-model")).toHaveLength(3);
  expect(screen.getAllByText(/Config: sha256:abcdef012345/)).toHaveLength(3);
  const executionDetails = screen.getAllByText("Execution details").map((summary) => summary.closest("details"));
  expect(executionDetails).toHaveLength(3);
  executionDetails.forEach((details, index) => {
    expect(details).not.toHaveAttribute("open");
    expect(details?.querySelector("pre")?.textContent).toBe(JSON.stringify(saved.candidates[index].identity, null, 2));
  });
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Human editorial note");
});

it("keeps explanation and provenance JSON inspectable without replacing reviewer notes", async () => {
  const saved = review({ revealed: true, revision: 1, decision: { revision: 1, outcome: "skip",
    selectedCandidateIds: [], notes: "Human editorial note", createdAt: "2026-10-30T12:00:00Z" } });
  const evidence = { changes: { explanation: "Artifact explanation" }, provenance: { source: "retained" }, completion: { state: "finished" } };
  vi.mocked(fetchHumanReviewCandidateEvidence).mockResolvedValue(evidence);
  show(saved);
  fireEvent.click(screen.getByRole("button", { name: "Show explanations and provenance" }));
  const summary = await screen.findByText("Explanation and provenance details");
  const details = summary.closest("details");
  expect(details).not.toHaveAttribute("open");
  expect(details?.querySelector("pre")?.textContent).toBe(JSON.stringify(evidence, null, 2));
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Human editorial note");
});

it("keeps exported review JSON alive through the browser download handoff", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:review-export"), revokeObjectURL: vi.fn() });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const realSetTimeout = globalThis.setTimeout;
  let revoke: (() => void) | undefined;
  const timers = vi.spyOn(globalThis, "setTimeout").mockImplementation(((handler: () => void, delay?: number, ...rest: unknown[]) => {
    if (delay === 1000 && String(handler).includes("revokeObjectURL")) { revoke = handler; return 0; }
    return realSetTimeout(handler, delay, ...rest);
  }) as unknown as typeof setTimeout);
  onTestFinished(() => { timers.mockRestore(); });
  vi.mocked(fetchHumanReviewEvidence).mockResolvedValue({
    version: 1, reviewer_id: "reviewer", collection_id: GROUP, renderer_policy_version: "policy", task_digest: "digest",
    contract_snapshot: {}, contract_digest: "contract", membership_digest: "membership", display_policy: {}, coverage: [],
    presentation: { group_id: GROUP, task_id: TASK, state: "ready", intended_count: 3, eligible_count: 3,
      unavailable_count: 0, coverage: [], collection_id: GROUP, renderer_policy_version: "policy", is_current_policy: true,
      previously_revealed: false, presentation_id: GROUP, revision: 1, revealed: true, can_review: true,
      candidates: IDS.map((candidateId, index) => ({ candidate_id: candidateId, label: ["C", "A", "B"][index], notices: [], identity: null })),
      decision: { revision: 1, outcome: "skip", selected_candidate_ids: [], notes: "", created_at: "2026-10-30T12:00:00Z" } },
    revisions: [], machine_measures: [],
  });
  show(review({ revealed: true, revision: 1, decision: { revision: 1, outcome: "skip",
    selectedCandidateIds: [], notes: "", createdAt: "2026-10-30T12:00:00Z" } }));
  fireEvent.click(await screen.findByRole("button", { name: "Export review JSON" }));
  await waitFor(() => expect(fetchHumanReviewEvidence).toHaveBeenCalledWith(GROUP, TASK, "export", undefined, undefined));
  await waitFor(() => expect(click).toHaveBeenCalledTimes(1));
  expect(revoke).toBeDefined();
  expect(URL.revokeObjectURL).not.toHaveBeenCalled();
  revoke!();
  expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:review-export");
});

it.each(["Skip", "None acceptable"])("clears candidates for %s and reveals only after persistence", async (choice) => {
  const outcome = choice === "Skip" ? "skip" : "none";
  vi.mocked(saveHumanReview).mockResolvedValue(review({ revealed: true, revision: 1, decision: {
    revision: 1, outcome, selectedCandidateIds: [], notes: "", createdAt: "2026-10-30T12:00:00Z" } }));
  show(); fireEvent.click(screen.getByRole("checkbox", { name: "Candidate C" }));
  fireEvent.click(screen.getByRole("radio", { name: choice }));
  expect(screen.getByRole("checkbox", { name: "Candidate C" })).not.toBeChecked();
  expect(screen.queryByRole("button", { name: "Export review JSON" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  await waitFor(() => expect(saveHumanReview).toHaveBeenCalledWith(GROUP, TASK, expect.objectContaining({ outcome, selectedCandidateIds: [] })));
  expect(await screen.findByRole("button", { name: "Export review JSON" })).toBeEnabled();
});

it("preserves edits on conflict until the reviewer explicitly loads the remote saved revision", async () => {
  vi.mocked(saveHumanReview).mockRejectedValue(new ApiRequestError("stale", 409));
  vi.mocked(fetchHumanReview).mockResolvedValue(review({ revision: 2, revealed: true, decision: { revision: 2,
    outcome: "none", selectedCandidateIds: [], notes: "Saved in another tab", createdAt: "2026-10-30T12:00:00Z" } }));
  show(); fireEvent.click(screen.getByRole("radio", { name: "Skip" }));
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: "My unsaved notes" } });
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  await screen.findByText(/Your edits remain here/);
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("My unsaved notes");
  expect(screen.getByRole("button", { name: "Save decision and reveal identities" })).toBeDisabled();
  expect(fetchHumanReview).not.toHaveBeenCalled();
  expect(openHumanReview).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: "Rebuild review display" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Reload saved decision" }));
  await waitFor(() => expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Saved in another tab"));
  expect(screen.getByRole("radio", { name: "None acceptable" })).toBeChecked();
  expect(screen.getByRole("button", { name: "Save updated decision" })).toBeEnabled();
  expect(openHumanReview).not.toHaveBeenCalled();
});

it("reuses an idempotency key for the same decision after a transport error", async () => {
  vi.mocked(saveHumanReview).mockRejectedValue(new Error("Network interrupted"));
  show(); fireEvent.click(screen.getByRole("radio", { name: "Skip" }));
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  await screen.findByText("Network interrupted");
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  await waitFor(() => expect(saveHumanReview).toHaveBeenCalledTimes(2));
  expect(vi.mocked(saveHumanReview).mock.calls[0][2].idempotencyKey).toBe(vi.mocked(saveHumanReview).mock.calls[1][2].idempotencyKey);
});

it("keeps View access read-only while allowing complete document inspection", async () => {
  show(review({ canReview: false }));
  await screen.findByTitle("Candidate C revised document");
  expect(screen.getByRole("checkbox", { name: "Candidate C" })).toBeDisabled();
  expect(screen.getByLabelText("Notes (optional)")).toBeDisabled();
  expect(screen.getByRole("button", { name: "Save decision and reveal identities" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  expect(saveHumanReview).not.toHaveBeenCalled();
});

it("closes delivered documents and evidence after a server access refusal", async () => {
  vi.mocked(saveHumanReview).mockRejectedValue(new ApiRequestError("Access revoked", 403));
  vi.mocked(fetchHumanReview).mockRejectedValue(new ApiRequestError("Read access revoked", 403));
  show(); await screen.findByTitle("Candidate C revised document");
  fireEvent.click(screen.getByRole("radio", { name: "Skip" }));
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  await screen.findByText(/documents and controls have been closed/);
  expect(screen.queryByTitle("Candidate C revised document")).toBeNull();
  expect(screen.queryByLabelText("Notes (optional)")).toBeNull();
});

it("preserves delivered documents and unsaved edits when a save loses only Edit access", async () => {
  vi.mocked(saveHumanReview).mockRejectedValue(new ApiRequestError("Edit access required", 403));
  vi.mocked(fetchHumanReview).mockResolvedValue(review({ canReview: false }));
  show(); const frame = await screen.findByTitle("Candidate C revised document");
  fireEvent.click(screen.getByRole("radio", { name: "Skip" }));
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: "Keep these local notes" } });
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  await screen.findByText(/View access: documents are read-only/);
  expect(screen.getByTitle("Candidate C revised document")).toBe(frame);
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Keep these local notes");
  expect(screen.getByRole("radio", { name: "Skip" })).toBeChecked();
  expect(screen.getByRole("button", { name: "Save decision and reveal identities" })).toBeDisabled();
});


it("shows prior exposure and earlier saved choices without loading obsolete documents", async () => {
  vi.mocked(fetchHumanReviewHistory).mockResolvedValue({ previouslyRevealed: true, presentations: [{
    collectionId: IDS[1], rendererPolicyVersion: "old-policy", isCurrentPolicy: false, presentationId: IDS[2],
    revision: 1, revealed: true, createdAt: "2026-10-30T12:00:00Z", decision: { revision: 1, outcome: "skip",
      selected_candidate_ids: [], notes: "Earlier notes", created_at: "2026-10-30T12:00:00Z" },
  }] });
  vi.mocked(fetchHumanReviewEvidence).mockRejectedValue(new Error("Export temporarily unavailable"));
  show(review({ previouslyRevealed: true }));
  expect(screen.getByText(/Identities were revealed in an earlier saved review/)).toBeInTheDocument();
  expect(fetchHumanReviewHistory).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Earlier reviews" }));
  await screen.findByText("Saved skip · revision 1 · earlier display version");
  expect(screen.getByText("Earlier notes")).toBeInTheDocument();
  expect(fetchHumanReviewDocument).not.toHaveBeenCalledWith(GROUP, TASK, IDS[2], expect.anything(), expect.anything());
  fireEvent.click(screen.getByRole("button", { name: "Export earlier review JSON" }));
  await waitFor(() => expect(fetchHumanReviewEvidence).toHaveBeenCalledWith(GROUP, TASK, "export", undefined, IDS[1]));
});

it("keeps the current display and saving available when an earlier collection export refuses stale credentials", async () => {
  vi.mocked(fetchHumanReviewHistory).mockResolvedValue({ previouslyRevealed: true, presentations: [{
    collectionId: IDS[1], rendererPolicyVersion: "old-policy", isCurrentPolicy: false, presentationId: IDS[2],
    revision: 1, revealed: true, createdAt: "2026-10-30T12:00:00Z", decision: { revision: 1, outcome: "skip",
      selected_candidate_ids: [], notes: "Earlier notes", created_at: "2026-10-30T12:00:00Z" },
  }] });
  vi.mocked(fetchHumanReviewEvidence).mockRejectedValue(new ApiRequestError("Review credential context changed; cached evidence is withheld", 409));
  vi.mocked(saveHumanReview).mockResolvedValue(review({ revealed: true, revision: 1, previouslyRevealed: true, decision: {
    revision: 1, outcome: "skip", selectedCandidateIds: [], notes: "Current notes", createdAt: "2026-10-30T12:00:00Z" } }));
  show(review({ previouslyRevealed: true }));
  const frame = await screen.findByTitle("Candidate C revised document");
  fireEvent.click(screen.getByRole("radio", { name: "Skip" }));
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: "Current notes" } });
  fireEvent.click(screen.getByRole("button", { name: "Earlier reviews" }));
  fireEvent.click(await screen.findByRole("button", { name: "Export earlier review JSON" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Review credential context changed; cached evidence is withheld");
  expect(fetchHumanReviewEvidence).toHaveBeenCalledExactlyOnceWith(GROUP, TASK, "export", undefined, IDS[1]);
  expect(screen.getByTitle("Candidate C revised document")).toBe(frame);
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Current notes");
  expect(screen.queryByRole("button", { name: "Rebuild review display" })).toBeNull();
  expect(screen.getByRole("button", { name: "Save decision and reveal identities" })).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  await waitFor(() => expect(saveHumanReview).toHaveBeenCalledWith(GROUP, TASK, expect.objectContaining({
    presentationId: GROUP, expectedRevision: 0, outcome: "skip", selectedCandidateIds: [], notes: "Current notes",
  })));
  expect(openHumanReview).not.toHaveBeenCalled();
});

it("removes previously loaded iframe bytes when the server rejects an obsolete display policy", async () => {
  const view = show();
  await screen.findByTitle("Candidate C revised document");
  vi.mocked(fetchHumanReviewDocument).mockRejectedValue(new ApiRequestError("Obsolete renderer policy", 409));
  await act(async () => { await view.client.invalidateQueries(); });
  await screen.findByText("Obsolete renderer policy");
  expect(screen.queryByTitle("Candidate C revised document")).toBeNull();
});

it("keeps redline, evidence, history, and preferences available when images are unavailable", async () => {
  const message = "Images from another run owner are unavailable. The text redline remains available.";
  const initial = review({ revealed: true, revision: 1, decision: { revision: 1, outcome: "skip",
    selectedCandidateIds: [], notes: "Saved notes", createdAt: "2026-10-30T12:00:00Z" } });
  vi.mocked(fetchHumanReviewDocument).mockRejectedValueOnce(new ApiRequestError(message, 409));
  vi.mocked(fetchHumanReviewCandidateEvidence).mockResolvedValue({ changes: "Retained explanation", provenance: {}, completion: {} });
  vi.mocked(fetchHumanReviewHistory).mockResolvedValue({ previouslyRevealed: true, presentations: [{
    collectionId: IDS[1], rendererPolicyVersion: "older-policy", isCurrentPolicy: false, presentationId: IDS[2],
    revision: 1, revealed: true, createdAt: "2026-10-29T12:00:00Z", decision: { revision: 1, outcome: "skip",
      selected_candidate_ids: [], notes: "Earlier notes", created_at: "2026-10-29T12:00:00Z" },
  }] });
  show(initial);
  expect(await screen.findByRole("alert")).toHaveTextContent(message);
  expect(screen.queryByRole("button", { name: "Rebuild review display" })).toBeNull();
  fireEvent.click(screen.getByRole("tab", { name: "Text redline" }));
  expect(await screen.findByTitle("Candidate C redline document")).toBeInTheDocument();
  expect(openHumanReview).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Show explanations and provenance" }));
  await screen.findByText("Explanation and provenance details");
  fireEvent.click(screen.getByRole("button", { name: "Earlier reviews" }));
  expect(await screen.findByText("Saved skip · revision 1 · earlier display version")).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: "Unsaved raster note" } });
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Unsaved raster note");
  expect(screen.getByRole("button", { name: "Save updated decision" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Export review JSON" })).toBeEnabled();
});

it.each<[string, Partial<HumanReview>]>([
  ["obsolete policy", { isCurrentPolicy: false }],
  ["preparation readiness", { state: "awaiting_preparation", presentationId: null, candidates: [] }],
])("requires an explicit rebuild for %s without loading stale documents", async (_label, overrides) => {
  show(review(overrides));
  expect(screen.getByRole("button", { name: "Rebuild review display" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Save decision and reveal identities" })).toBeDisabled();
  expect(fetchHumanReviewDocument).not.toHaveBeenCalled();
  expect(openHumanReview).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Rebuild review display" }));
  await screen.findByTitle("Candidate C revised document");
  expect(openHumanReview).toHaveBeenCalledExactlyOnceWith(GROUP, TASK);
  expect(screen.queryByRole("button", { name: "Rebuild review display" })).toBeNull();
});

it("rebuilds a refused display explicitly, keeping unsaved notes and earlier history while resetting candidate evidence", async () => {
  const initial = review({ revealed: true, revision: 1, decision: { revision: 1, outcome: "skip",
    selectedCandidateIds: [], notes: "Saved editorial note", createdAt: "2026-10-30T12:00:00Z" } });
  vi.mocked(fetchHumanReviewCandidateEvidence).mockResolvedValue({ changes: "Old explanation", provenance: {}, completion: {} });
  vi.mocked(fetchHumanReviewHistory).mockResolvedValue({ previouslyRevealed: true, presentations: [{
    collectionId: GROUP, rendererPolicyVersion: "old-policy", isCurrentPolicy: false, presentationId: GROUP,
    revision: 1, revealed: true, createdAt: "2026-10-30T12:00:00Z", decision: { revision: 1, outcome: "skip",
      selected_candidate_ids: [], notes: "Saved editorial note", created_at: "2026-10-30T12:00:00Z" },
  }] });
  let finish: (next: HumanReview) => void = () => {};
  vi.mocked(openHumanReview).mockImplementation(() => new Promise<HumanReview>((resolve) => { finish = resolve; }));
  const view = show(initial);
  await screen.findByTitle("Candidate C revised document");
  fireEvent.click(screen.getByRole("button", { name: "Show explanations and provenance" }));
  await screen.findByText("Explanation and provenance details");
  fireEvent.click(screen.getByRole("button", { name: "Earlier reviews" }));
  await screen.findByText("Saved skip · revision 1 · earlier display version");
  fireEvent.click(screen.getByRole("checkbox", { name: "Candidate A" }));
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: "Keep my unsaved notes" } });
  vi.mocked(fetchHumanReviewDocument).mockRejectedValueOnce(new ApiRequestError("Review credential context changed; cached evidence is withheld", 409));
  await act(async () => { await view.client.invalidateQueries({ queryKey: [...humanReviewKeys.task("reviewer", GROUP, TASK), "document"] }); });
  expect(await screen.findByRole("button", { name: "Rebuild review display" })).toBeEnabled();
  expect(screen.queryByTitle("Candidate C revised document")).toBeNull();
  expect(screen.queryByText("Explanation and provenance details")).toBeNull();
  expect(screen.queryByText(/Model: openai\/secret-model/)).toBeNull();
  expect(screen.getByRole("button", { name: "Save updated decision" })).toBeDisabled();
  expect(openHumanReview).not.toHaveBeenCalled();
  const deliverNotifications = queueReviewNotifications();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Rebuild review display" })); });
  expect(openHumanReview).toHaveBeenCalledExactlyOnceWith(GROUP, TASK);
  deliverNotifications();
  expect(screen.getByRole("button", { name: "Rebuilding review display…" })).toBeDisabled();
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Keep my unsaved notes");
  const next = review({ collectionId: IDS[1], presentationId: IDS[2], previouslyRevealed: true,
    candidates: [{ candidateId: TASK, label: "D", notices: [], identity: null },
      { candidateId: GROUP, label: "E", notices: [], identity: null }] });
  await act(async () => { finish(next); });
  await screen.findByTitle("Candidate D revised document");
  expect(openHumanReview).toHaveBeenCalledExactlyOnceWith(GROUP, TASK);
  expect(view.onSaved).toHaveBeenCalledWith(next);
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Keep my unsaved notes");
  expect(screen.getAllByRole("checkbox").every((checkbox) => !(checkbox as HTMLInputElement).checked)).toBe(true);
  expect(screen.queryByText("Explanation and provenance details")).toBeNull();
  expect(screen.getByText(/Identities were revealed in an earlier saved review/)).toBeInTheDocument();
  expect(await screen.findByText("Saved skip · revision 1 · earlier display version")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("checkbox", { name: "Candidate E" }));
  vi.mocked(saveHumanReview).mockResolvedValue(next);
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  await waitFor(() => expect(saveHumanReview).toHaveBeenCalledWith(GROUP, TASK, expect.objectContaining({
    presentationId: IDS[2], expectedRevision: 0, selectedCandidateIds: [GROUP], notes: "Keep my unsaved notes",
  })));
});

it("keeps a display refusal latched across document tabs until an explicit rebuild succeeds", async () => {
  const view = show();
  await screen.findByTitle("Candidate C revised document");
  vi.mocked(fetchHumanReviewDocument).mockRejectedValueOnce(new ApiRequestError("cached display policy is obsolete; prepare the current review", 409));
  await act(async () => { await view.client.invalidateQueries({ queryKey: [...humanReviewKeys.task("reviewer", GROUP, TASK), "document"] }); });
  await screen.findByRole("button", { name: "Rebuild review display" });
  fireEvent.click(screen.getByRole("tab", { name: "Original" }));
  expect(screen.queryByTitle("Candidate C original document")).toBeNull();
  expect(screen.getByRole("button", { name: "Save decision and reveal identities" })).toBeDisabled();
  expect(fetchHumanReviewDocument).toHaveBeenCalledTimes(2);
  fireEvent.click(screen.getByRole("button", { name: "Rebuild review display" }));
  await screen.findByTitle("Candidate C original document");
  expect(openHumanReview).toHaveBeenCalledExactlyOnceWith(GROUP, TASK);
});

it("does not attach a late explanation from the previous display to a rebuilt presentation", async () => {
  const initial = review({ revealed: true, revision: 1, decision: { revision: 1, outcome: "skip",
    selectedCandidateIds: [], notes: "", createdAt: "2026-10-30T12:00:00Z" } });
  let finish: (payload: Awaited<ReturnType<typeof fetchHumanReviewCandidateEvidence>>) => void = () => {};
  vi.mocked(fetchHumanReviewCandidateEvidence).mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
  vi.mocked(openHumanReview).mockResolvedValue({ ...initial, collectionId: IDS[1], presentationId: IDS[2], previouslyRevealed: true });
  const view = show(initial);
  await screen.findByTitle("Candidate C revised document");
  fireEvent.click(screen.getByRole("button", { name: "Show explanations and provenance" }));
  vi.mocked(fetchHumanReviewDocument).mockRejectedValueOnce(new ApiRequestError("Review credential context changed; cached evidence is withheld", 409));
  await act(async () => { await view.client.invalidateQueries({ queryKey: [...humanReviewKeys.task("reviewer", GROUP, TASK), "document"] }); });
  vi.mocked(fetchHumanReviewDocument).mockResolvedValue("<p>Renewed display</p>");
  fireEvent.click(await screen.findByRole("button", { name: "Rebuild review display" }));
  expect(await screen.findByTitle("Candidate C revised document")).toHaveAttribute("srcdoc", "<p>Renewed display</p>");
  await act(async () => { finish({ changes: "Old display explanation", provenance: {}, completion: {} }); });
  expect(screen.queryByText("Explanation and provenance details")).toBeNull();
  expect(screen.getByRole("button", { name: "Show explanations and provenance" })).toBeEnabled();
});

it.each([
  "Review credential context changed; cached evidence is withheld",
  "display presentation changed; reload before saving",
])("requires rebuilding instead of decision reload after save refusal: %s", async (message) => {
  vi.mocked(saveHumanReview).mockRejectedValue(new ApiRequestError(message, 409));
  show();
  await screen.findByTitle("Candidate C revised document");
  fireEvent.click(screen.getByRole("radio", { name: "Skip" }));
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: "Keep local notes" } });
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  expect(await screen.findByRole("button", { name: "Rebuild review display" })).toBeEnabled();
  expect(screen.getByRole("alert")).toHaveTextContent(message);
  expect(screen.queryByRole("button", { name: "Reload saved decision" })).toBeNull();
  expect(screen.queryByTitle("Candidate C revised document")).toBeNull();
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Keep local notes");
  expect(fetchHumanReview).not.toHaveBeenCalled();
  expect(openHumanReview).not.toHaveBeenCalled();
});

it("keeps history and export available but disables saves at the revision limit", async () => {
  const message = "This review has reached its revision limit. Your saved history remains available.";
  const initial = review({ revealed: true, revision: 1, decision: { revision: 1, outcome: "skip",
    selectedCandidateIds: [], notes: "Saved notes", createdAt: "2026-10-30T12:00:00Z" } });
  vi.mocked(saveHumanReview).mockRejectedValueOnce(new ApiRequestError(message, 409));
  vi.mocked(fetchHumanReviewHistory).mockResolvedValue({ previouslyRevealed: true, presentations: [{
    collectionId: IDS[1], rendererPolicyVersion: "older-policy", isCurrentPolicy: false, presentationId: IDS[2],
    revision: 1, revealed: true, createdAt: "2026-10-29T12:00:00Z", decision: { revision: 1, outcome: "skip",
      selected_candidate_ids: [], notes: "Earlier notes", created_at: "2026-10-29T12:00:00Z" },
  }] });
  vi.mocked(fetchHumanReviewEvidence).mockRejectedValueOnce(new Error("Export temporarily unavailable"));
  show(initial);
  const frame = await screen.findByTitle("Candidate C revised document");
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: "Unsaved quota note" } });
  fireEvent.click(screen.getByRole("button", { name: "Save updated decision" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(message);
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Unsaved quota note");
  expect(screen.getByRole("button", { name: "Save updated decision" })).toBeDisabled();
  expect(screen.queryByRole("button", { name: "Reload saved decision" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Rebuild review display" })).toBeNull();
  expect(screen.getByTitle("Candidate C revised document")).toBe(frame);
  expect(openHumanReview).not.toHaveBeenCalled();
  expect(fetchHumanReview).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: "Keep editing locally" } });
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Keep editing locally");
  expect(screen.getByRole("button", { name: "Save updated decision" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Earlier reviews" }));
  expect(await screen.findByText("Saved skip · revision 1 · earlier display version")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Export earlier review JSON" }));
  await waitFor(() => expect(fetchHumanReviewEvidence).toHaveBeenCalledExactlyOnceWith(GROUP, TASK, "export", undefined, IDS[1]));
  expect(screen.queryByRole("button", { name: "Reload saved decision" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Rebuild review display" })).toBeNull();
  expect(screen.getByTitle("Candidate C revised document")).toBe(frame);
});

it("withholds local document bytes and saving when a current read switches presentations", async () => {
  const view = show();
  await screen.findByTitle("Candidate C revised document");
  fireEvent.click(screen.getByRole("checkbox", { name: "Candidate C" }));
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: "Local comparison notes" } });
  vi.mocked(fetchHumanReview).mockResolvedValue(review({ collectionId: IDS[1], presentationId: IDS[2] }));
  const deliverNotifications = queueReviewNotifications();
  await act(async () => {
    await view.client.invalidateQueries({ queryKey: humanReviewKeys.task("reviewer", GROUP, TASK), exact: true });
    expect(view.client.getQueryData(humanReviewKeys.task("reviewer", GROUP, TASK))).toMatchObject({ collectionId: IDS[1], presentationId: IDS[2] });
  });
  deliverNotifications();
  expect(screen.queryByTitle("Candidate C revised document")).toBeNull();
  expect(screen.getByRole("button", { name: "Save decision and reveal identities" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Rebuild review display" })).toBeEnabled();
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Local comparison notes");
  expect(screen.getByRole("checkbox", { name: "Candidate C" })).toBeChecked();
  expect(openHumanReview).not.toHaveBeenCalled();
  expect(saveHumanReview).not.toHaveBeenCalled();
});

it.each(["unavailable", "revoked"])("keeps %s credential rebuild failures explicit without retrying or discarding local notes", async (reason) => {
  vi.mocked(openHumanReview).mockRejectedValue(new ApiRequestError(`Review credential context is ${reason}`, 409));
  show(review({ isCurrentPolicy: false, decision: { revision: 1, outcome: "skip", selectedCandidateIds: [],
    notes: "Retain these notes", createdAt: "2026-10-30T12:00:00Z" } }));
  fireEvent.click(screen.getByRole("button", { name: "Rebuild review display" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(`Review credential context is ${reason}`);
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Retain these notes");
  expect(screen.getByRole("button", { name: "Save updated decision" })).toBeDisabled();
  expect(screen.queryByTitle("Candidate C revised document")).toBeNull();
  expect(openHumanReview).toHaveBeenCalledExactlyOnceWith(GROUP, TASK);
  expect(fetchHumanReview).not.toHaveBeenCalled();
  expect(fetchHumanReviewDocument).not.toHaveBeenCalled();
});

it("reports a nonready preparation response without adopting it or loading documents", async () => {
  vi.mocked(openHumanReview).mockResolvedValue(review({ state: "invalid_evidence", presentationId: null, candidates: [] }));
  const view = show(review({ isCurrentPolicy: false }));
  fireEvent.click(screen.getByRole("button", { name: "Rebuild review display" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Review display is unavailable (invalid evidence).");
  expect(view.onSaved).not.toHaveBeenCalled();
  expect(fetchHumanReviewDocument).not.toHaveBeenCalled();
  expect(openHumanReview).toHaveBeenCalledExactlyOnceWith(GROUP, TASK);
});

it("preserves local notes when a rebuild loses only Edit access", async () => {
  vi.mocked(openHumanReview).mockRejectedValue(new ApiRequestError("Edit access required", 403));
  vi.mocked(fetchHumanReview).mockResolvedValue(review({ canReview: false, isCurrentPolicy: false }));
  show(review({ isCurrentPolicy: false, decision: { revision: 1, outcome: "skip", selectedCandidateIds: [],
    notes: "Keep my local notes", createdAt: "2026-10-30T12:00:00Z" } }));
  fireEvent.click(screen.getByRole("button", { name: "Rebuild review display" }));
  await screen.findByText(/View access: documents are read-only/);
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Keep my local notes");
  expect(screen.getByRole("button", { name: "Rebuild review display" })).toBeDisabled();
  expect(screen.queryByText(/documents and controls have been closed/)).toBeNull();
  expect(screen.queryByTitle("Candidate C revised document")).toBeNull();
  expect(openHumanReview).toHaveBeenCalledExactlyOnceWith(GROUP, TASK);
});
