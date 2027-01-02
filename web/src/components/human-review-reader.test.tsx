import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { defaultScheduler, notifyManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, expect, it, onTestFinished, vi } from "vitest";
import { ApiRequestError } from "@/data/client";
import { fetchHumanReview, fetchHumanReviewCandidateEvidence, fetchHumanReviewDocument,
  fetchHumanReviewEvidence, humanReviewKeys, openHumanReview, saveHumanReview, type HumanReview } from "@/data/human-reviews-client";
import { HumanReviewReader } from "./human-review-reader";

vi.mock("@/data/human-reviews-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/human-reviews-client")>(),
  fetchHumanReview: vi.fn(), fetchHumanReviewDocument: vi.fn(), fetchHumanReviewCandidateEvidence: vi.fn(),
  fetchHumanReviewEvidence: vi.fn(), openHumanReview: vi.fn(), saveHumanReview: vi.fn(),
}));
const GROUP = "63e9790c-66c5-489b-90de-09fe18ed07fa";
const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const IDS = ["3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10", "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10", "5990fc52-2a51-4a02-9a8a-0b4f4f3e2c10"];

/** Provide three frozen candidates whose labels are assigned by the server. */
function review(overrides: Partial<HumanReview> = {}): HumanReview {
  return { groupId: GROUP, taskId: TASK, state: "ready", intendedCount: 3, eligibleCount: 3,
    unavailableCount: 0, coverage: [], collectionId: GROUP, roundNumber: 1, presentationId: GROUP, revision: 0, revealed: false, canReview: true,
    candidates: IDS.map((candidateId, index) => ({ candidateId, label: ["C", "A", "B"][index], taskId: TASK, version: 1, notices: [],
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
  fireEvent.click(screen.getByRole("tab", { name: "Redline" }));
  await waitFor(() => expect(fetchHumanReviewDocument).toHaveBeenCalledWith(GROUP, TASK, IDS[2], "original", expect.any(AbortSignal)));
  expect(fetchHumanReviewDocument).toHaveBeenCalledWith(GROUP, TASK, IDS[2], "revised", expect.any(AbortSignal));
});

it("shows Redline as the revised page with its changes marked, in the same passive iframe", async () => {
  const head = '<!doctype html><html><head><meta http-equiv="Content-Security-Policy" content="script-src \'none\'"></head><body>';
  vi.mocked(fetchHumanReviewDocument).mockImplementation(async (_group, _task, _id, kind) =>
    `${head}<p>${kind === "original" ? "The cat sat" : "The big cat sat"}</p></body></html>`);
  show();
  fireEvent.click(await screen.findByRole("tab", { name: "Redline" }));

  const frame = await screen.findByTitle("Candidate C redline document");
  expect(frame).toHaveAttribute("sandbox", "");
  const paragraph = new DOMParser().parseFromString(frame.getAttribute("srcdoc")!, "text/html").querySelector("p")!;
  expect([paragraph.textContent, [...paragraph.querySelectorAll("ins.ge-redline")].map((mark) => mark.textContent)])
    .toEqual(["The big cat sat", ["big"]]);
  expect(frame.getAttribute("srcdoc")).toContain("Content-Security-Policy");
  expect(screen.getByText(/1 word added, 0 words removed/)).toBeInTheDocument();
  expect(screen.getByText(/a changed image, chart or diagram label, link target, style or spacing is not marked/)).toBeInTheDocument();
  expect(fetchHumanReviewDocument).not.toHaveBeenCalledWith(GROUP, TASK, IDS[2], "redline", expect.any(AbortSignal));
});

it("falls back to the text redline when marking the page fails", async () => {
  const marking = await import("@/lib/document-redline");
  const failing = vi.spyOn(marking, "markRedline").mockImplementation(() => { throw new RangeError("Array buffer allocation failed"); });
  vi.mocked(fetchHumanReviewDocument).mockImplementation(async (_group, _task, _id, kind) =>
    kind === "redline" ? "<!doctype html><pre>--- Original</pre>" : "<!doctype html><p>Text</p>");
  show();
  fireEvent.click(await screen.findByRole("tab", { name: "Redline" }));

  expect(await screen.findByText("This page could not be marked, so this is the text redline.")).toBeInTheDocument();
  await waitFor(() => expect(screen.getByTitle("Candidate C redline document")).toHaveAttribute("srcdoc", "<!doctype html><pre>--- Original</pre>"));
  failing.mockRestore();
});

it("falls back to the text redline when a document has no page text to mark", async () => {
  vi.mocked(fetchHumanReviewDocument).mockImplementation(async (_group, _task, _id, kind) =>
    kind === "redline" ? "<!doctype html><pre>--- Original</pre>" : kind === "original" ? "<!doctype html><img alt=''>" : "<!doctype html><p>Text</p>");
  show();
  fireEvent.click(await screen.findByRole("tab", { name: "Redline" }));

  expect(await screen.findByText("A document has no page text to mark, so this is the text redline.")).toBeInTheDocument();
  await waitFor(() => expect(screen.getByTitle("Candidate C redline document")).toHaveAttribute("srcdoc", "<!doctype html><pre>--- Original</pre>"));
});

it("saves a tied subset and notes, then restores the saved revision and selection on reload", async () => {
  const saved = review({ revealed: true, revision: 1, decision: { revision: 1, outcome: "tie",
    selectedCandidateIds: IDS.slice(0, 2), notes: "Clearer introductions", shownTaskIds: [], createdAt: "2026-10-30T12:00:00Z" } });
  vi.mocked(saveHumanReview).mockResolvedValue(saved);
  const view = show();
  fireEvent.click(screen.getByRole("checkbox", { name: "Candidate C" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Candidate A" }));
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: "Clearer introductions" } });
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  await waitFor(() => expect(saveHumanReview).toHaveBeenCalledWith(GROUP, TASK, { presentationId: GROUP, expectedRevision: 0,
    idempotencyKey: expect.any(String), outcome: "tie", selectedCandidateIds: IDS.slice(0, 2), notes: "Clearer introductions",
    shownTaskIds: [TASK] }));
  await screen.findByText("Saved tie · revision 1");
  expect(screen.getAllByText("Model: openai/secret-model")).toHaveLength(3);
  view.unmount(); show(saved);
  expect(screen.getByRole("checkbox", { name: "Candidate C" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Candidate A" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Candidate B" })).not.toBeChecked();
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Clearer introductions");
});

it("shows any set of task versions and saves only the picks it showed", async () => {
  const later = "238920ac-ccea-4887-b7f7-d8e53cd0d2f3";
  const twoVersions = review({ candidates: review().candidates.map((item, index) =>
    index === 2 ? { ...item, taskId: later, version: 2 } : item) });
  vi.mocked(saveHumanReview).mockResolvedValue({ ...twoVersions, revealed: true, revision: 1, decision: { revision: 1,
    outcome: "favorite", selectedCandidateIds: [IDS[2]], notes: "", shownTaskIds: [later], createdAt: "2026-11-01T12:00:00Z" } });
  show(twoVersions);
  expect(screen.getAllByRole("option").map((item) => item.textContent)).toEqual(["Candidate C · v1", "Candidate A · v1", "Candidate B · v2"]);
  fireEvent.click(screen.getByRole("checkbox", { name: "Candidate C · v1" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "v1 (2 outputs)" }));
  // The last version shown stays shown, and a hidden version's pick is kept but not saved.
  expect(screen.getByRole("checkbox", { name: "v2 (1 output)" })).toBeDisabled();
  expect(screen.queryByRole("checkbox", { name: "Candidate C · v1" })).toBeNull();
  expect(screen.getAllByRole("option").map((item) => item.textContent)).toEqual(["Candidate B · v2"]);
  fireEvent.click(screen.getByRole("checkbox", { name: "Candidate B · v2" }));
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  await waitFor(() => expect(saveHumanReview).toHaveBeenCalledWith(GROUP, TASK, expect.objectContaining({
    outcome: "favorite", selectedCandidateIds: [IDS[2]], shownTaskIds: [later] })));
});

it("shows compact harness and model identity while keeping the complete identity in collapsed details", async () => {
  const saved = review({ revealed: true, revision: 1, decision: { revision: 1, outcome: "skip",
    selectedCandidateIds: [], notes: "Human editorial note", shownTaskIds: [], createdAt: "2026-10-30T12:00:00Z" } });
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
    selectedCandidateIds: [], notes: "Human editorial note", shownTaskIds: [], createdAt: "2026-10-30T12:00:00Z" } });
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
    task_org: "writing-article", task_name: "editorial-workflow",
    contract_snapshot: {}, contract_digest: "contract", membership_digest: "membership", coverage: [],
    presentation: { group_id: GROUP, task_id: TASK, state: "ready", intended_count: 3, eligible_count: 3,
      unavailable_count: 0, coverage: [], collection_id: GROUP, round_number: 1, presentation_id: GROUP, revision: 1, revealed: true, can_review: true,
      candidates: IDS.map((candidateId, index) => ({ candidate_id: candidateId, label: ["C", "A", "B"][index], task_id: TASK, version: 1, notices: [], identity: null })),
      decision: { revision: 1, outcome: "skip", selected_candidate_ids: [], notes: "", shown_task_ids: [], created_at: "2026-10-30T12:00:00Z" } },
    revisions: [], machine_measures: [],
  });
  show(review({ revealed: true, revision: 1, decision: { revision: 1, outcome: "skip",
    selectedCandidateIds: [], notes: "", shownTaskIds: [], createdAt: "2026-10-30T12:00:00Z" } }));
  fireEvent.click(await screen.findByRole("button", { name: "Export review JSON" }));
  // The export names the round this reader holds, which may no longer be the newest.
  await waitFor(() => expect(fetchHumanReviewEvidence).toHaveBeenCalledWith(GROUP, TASK, "export", GROUP));
  await waitFor(() => expect(click).toHaveBeenCalledTimes(1));
  expect(revoke).toBeDefined();
  expect(URL.revokeObjectURL).not.toHaveBeenCalled();
  revoke!();
  expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:review-export");
});

it.each(["Skip", "None acceptable"])("clears candidates for %s and reveals only after persistence", async (choice) => {
  const outcome = choice === "Skip" ? "skip" : "none";
  vi.mocked(saveHumanReview).mockResolvedValue(review({ revealed: true, revision: 1, decision: {
    revision: 1, outcome, selectedCandidateIds: [], notes: "", shownTaskIds: [], createdAt: "2026-10-30T12:00:00Z" } }));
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
  vi.mocked(openHumanReview).mockResolvedValue(review({ revision: 2, revealed: true, decision: { revision: 2,
    outcome: "none", selectedCandidateIds: [], notes: "Saved in another tab", shownTaskIds: [], createdAt: "2026-10-30T12:00:00Z" } }));
  show(); fireEvent.click(screen.getByRole("radio", { name: "Skip" }));
  fireEvent.change(screen.getByLabelText("Notes (optional)"), { target: { value: "My unsaved notes" } });
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  await screen.findByText(/Your edits remain here/);
  expect(screen.getByLabelText("Notes (optional)")).toHaveValue("My unsaved notes");
  expect(screen.getByRole("button", { name: "Save decision and reveal identities" })).toBeDisabled();
  expect(fetchHumanReview).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: "Rebuild review display" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Reload saved decision" }));
  await waitFor(() => expect(screen.getByLabelText("Notes (optional)")).toHaveValue("Saved in another tab"));
  expect(screen.getByRole("radio", { name: "None acceptable" })).toBeChecked();
  expect(screen.getByRole("button", { name: "Save updated decision" })).toBeEnabled();
});

it("offers a newer round as soon as it forms, instead of a save that cannot land", async () => {
  const later = IDS.map((id) => `6${id.slice(1)}`);
  vi.mocked(fetchHumanReview).mockResolvedValue(review({ collectionId: TASK, roundNumber: 2, presentationId: null, candidates: [] }));
  vi.mocked(openHumanReview).mockResolvedValue(review({ collectionId: TASK, roundNumber: 2, presentationId: TASK,
    candidates: review().candidates.map((item, index) => ({ ...item, candidateId: later[index] })) }));
  const { client } = show();
  await act(() => client.invalidateQueries({ queryKey: humanReviewKeys.task("reviewer", GROUP, TASK) }));
  expect(await screen.findByText(/Round 2 of this comparison is ready/)).toBeVisible();
  expect(screen.getByRole("button", { name: "Save decision and reveal identities" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Open round 2" }));
  await waitFor(() => expect(openHumanReview).toHaveBeenCalledWith(GROUP, TASK));
  await waitFor(() => expect(fetchHumanReviewDocument).toHaveBeenLastCalledWith(GROUP, TASK, later[0], "revised", expect.any(AbortSignal)));
  expect(screen.queryByText(/Round 2 of this comparison is ready/)).toBeNull();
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

it("never downloads a frozen document again on a group review event", async () => {
  const { client } = show();
  await waitFor(() => expect(fetchHumanReviewDocument).toHaveBeenCalledTimes(1));
  await screen.findByTitle(/candidate/i);
  await act(() => client.invalidateQueries({ queryKey: humanReviewKeys.group("reviewer", GROUP) }));
  await waitFor(() => expect(fetchHumanReview).toHaveBeenCalled());
  expect(fetchHumanReviewDocument).toHaveBeenCalledTimes(1);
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


it("does not download a pending export after the review closes", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:review-export"), revokeObjectURL: vi.fn() });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  onTestFinished(() => { click.mockRestore(); });
  let finish: (payload: { collection_id: string }) => void = () => {};
  vi.mocked(fetchHumanReviewEvidence).mockReturnValue(new Promise((resolve) => { finish = resolve as typeof finish; }));
  const view = show(review({ revealed: true, revision: 1, decision: { revision: 1, outcome: "skip",
    selectedCandidateIds: [], notes: "", shownTaskIds: [], createdAt: "2026-10-30T12:00:00Z" } }));
  fireEvent.click(await screen.findByRole("button", { name: "Export review JSON" }));
  await waitFor(() => expect(fetchHumanReviewEvidence).toHaveBeenCalledOnce());
  view.unmount();
  await act(async () => { finish({ collection_id: GROUP }); await Promise.resolve(); });
  expect(click).not.toHaveBeenCalled();
});

it("retries a save whose reply was lost after a newer round forms, replaying it from its round", async () => {
  vi.mocked(saveHumanReview).mockRejectedValueOnce(new Error("Network interrupted")).mockResolvedValueOnce(review({
    revision: 1, revealed: true, decision: { revision: 1, outcome: "skip", selectedCandidateIds: [], notes: "", shownTaskIds: [], createdAt: "2026-11-01T00:00:00Z" } }));
  const { client } = show(); fireEvent.click(screen.getByRole("radio", { name: "Skip" }));
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  expect(await screen.findByText("Network interrupted")).toBeVisible();
  vi.mocked(fetchHumanReview).mockResolvedValue(review({ collectionId: TASK, roundNumber: 2, presentationId: null, candidates: [] }));
  await act(() => client.invalidateQueries({ queryKey: humanReviewKeys.task("reviewer", GROUP, TASK) }));
  expect(await screen.findByText(/Round 2 of this comparison is ready/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Save decision and reveal identities" }));
  await waitFor(() => expect(saveHumanReview).toHaveBeenCalledTimes(2));
  expect(vi.mocked(saveHumanReview).mock.calls[1][2].idempotencyKey).toBe(vi.mocked(saveHumanReview).mock.calls[0][2].idempotencyKey);
  expect(await screen.findByText(/Saved revision 1/)).toBeVisible();
  expect(screen.getByText(/Round 2 of this comparison is ready/)).toBeVisible();
});

it("draws the document views as bold tabs that arrows walk without switching", async () => {
  show();
  const [original, revised, redline] = within(await screen.findByRole("tablist", { name: "Document view" })).getAllByRole("tab");
  expect([original!.tabIndex, revised!.tabIndex, redline!.tabIndex]).toEqual([-1, 0, -1]);
  expect(revised).toHaveClass("font-bold", "border-accent", "text-accent");
  expect(redline).toHaveClass("font-bold", "text-muted");
  revised!.focus();
  fireEvent.keyDown(revised!, { key: "ArrowRight" });
  expect(redline).toHaveFocus();
  expect(redline).toHaveAttribute("aria-selected", "false");
});
