"use client";

import { useRef, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { ApiRequestError } from "@/data/client";
import {
  fetchHumanReview, fetchHumanReviewHistory, fetchHumanReviewDocument, fetchHumanReviewEvidence, fetchHumanReviewCandidateEvidence, saveHumanReview,
  humanReviewKeys, type HumanReview, type HumanReviewDocument, type HumanReviewOutcome,
  type HumanReviewSave,
} from "@/data/human-reviews-client";

const buttonClass = "rounded border border-border px-3 py-1.5 text-xs disabled:opacity-40";

/** Display complete passive documents alongside host-owned categorical review controls. */
export function HumanReviewReader({ initialReview, devUserId, onSaved, onClose }: {
  initialReview: HumanReview; devUserId: string; onSaved: (review: HumanReview) => void; onClose: () => void;
}) {
  const [review, setReview] = useState(initialReview);
  const [candidateId, setCandidateId] = useState(initialReview.candidates[0]?.candidateId ?? "");
  const [view, setView] = useState<HumanReviewDocument>("revised");
  const [selected, setSelected] = useState(initialReview.decision?.selectedCandidateIds ?? []);
  const [outcome, setOutcome] = useState<"preferred" | "none" | "skip">(
    initialReview.decision?.outcome === "none" || initialReview.decision?.outcome === "skip"
      ? initialReview.decision.outcome : "preferred",
  );
  const [notes, setNotes] = useState(initialReview.decision?.notes ?? "");
  const [notice, setNotice] = useState("");
  const [evidence, setEvidence] = useState<unknown>(null);
  const [showHistory, setShowHistory] = useState(false);
  const history = useQuery({
    queryKey: [...humanReviewKeys.task(devUserId, review.groupId, review.taskId), "history", review.collectionId],
    queryFn: ({ signal }) => fetchHumanReviewHistory(review.groupId, review.taskId, signal),
    enabled: showHistory, retry: false, gcTime: 0, refetchOnWindowFocus: false,
  });
  const saveIntent = useRef<{ body: string; key: string } | null>(null);
  const candidate = review.candidates.find((item) => item.candidateId === candidateId);
  const document = useQuery({
    queryKey: [...humanReviewKeys.task(devUserId, review.groupId, review.taskId), "document", candidateId, view],
    queryFn: ({ signal }) => fetchHumanReviewDocument(review.groupId, review.taskId, candidateId, view, signal),
    enabled: candidate !== undefined, retry: false, gcTime: 0, refetchOnWindowFocus: false,
  });
  /** Adopt the authoritative revision only after a save or an explicit reload. */
  function adopt(next: HumanReview) {
    setReview(next); setCandidateId((previous) => next.candidates.some((item) => item.candidateId === previous) ? previous : next.candidates[0]?.candidateId ?? ""); setSelected(next.decision?.selectedCandidateIds ?? []);
    setOutcome(next.decision?.outcome === "none" || next.decision?.outcome === "skip" ? next.decision.outcome : "preferred");
    setNotes(next.decision?.notes ?? ""); setEvidence(null); saveIntent.current = null; onSaved(next);
  }
  const save = useMutation({
    mutationFn: (input: HumanReviewSave) => saveHumanReview(review.groupId, review.taskId, input),
    onSuccess: (next) => { adopt(next); setNotice(`Saved revision ${next.revision}. Identities are revealed.`); },
  });
  const reload = useMutation({
    mutationFn: () => fetchHumanReview(review.groupId, review.taskId),
    onSuccess: (next) => { adopt(next); save.reset(); setNotice("Loaded the saved decision. Local edits were replaced."); },
  });
  const reveal = useMutation({
    mutationFn: (id: string) => fetchHumanReviewCandidateEvidence(review.groupId, review.taskId, id),
    onSuccess: (payload, id) => { if (id === candidateId) setEvidence(payload); },
  });
  const exporting = useMutation({
    mutationFn: (collectionId?: string) => fetchHumanReviewEvidence(review.groupId, review.taskId, "export", undefined, collectionId),
    onSuccess: (payload) => {
      const url = URL.createObjectURL(new Blob([JSON.stringify(payload, null, 2) + "\n"], { type: "application/json" }));
      const link = window.document.createElement("a"); link.href = url;
      link.download = `human-review-${review.taskId}-${payload.collection_id}.json`; link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    },
  });
  const accessDenied = [document.error, save.error, reload.error, reveal.error, exporting.error, history.error]
    .some((error) => error instanceof ApiRequestError && [403, 404].includes(error.status));
  const conflict = save.error instanceof ApiRequestError && save.error.status === 409;
  const canSave = review.presentationId !== null && review.state === "ready" && review.canReview && !save.isPending && !reload.isPending && !conflict
    && (outcome !== "preferred" || selected.length > 0);
  /** Reuse the same idempotency key when an identical save is retried after a transport failure. */
  function record() {
    if (!canSave) return;
    const choice: HumanReviewOutcome = outcome === "preferred" ? selected.length === 1 ? "favorite" : "tie" : outcome;
    const input = { presentationId: review.presentationId!, expectedRevision: review.revision, outcome: choice,
      selectedCandidateIds: outcome === "preferred" ? selected : [], notes };
    const body = JSON.stringify(input);
    if (saveIntent.current?.body !== body) saveIntent.current = { body, key: crypto.randomUUID() };
    save.mutate({ ...input, idempotencyKey: saveIntent.current.key });
  }
  /** Selecting no acceptable output or skip clears all candidate selections. */
  function chooseOutcome(next: "preferred" | "none" | "skip") {
    setOutcome(next); if (next !== "preferred") setSelected([]); setNotice("");
  }

  if (accessDenied) return <section aria-label="Human output review" className="mt-3 grid gap-3 p-3">
    <p role="alert" className="text-err">Access to this review is no longer available. Its documents and controls have been closed.</p>
    <button type="button" className={buttonClass} onClick={onClose}>Close review</button>
  </section>;
  return <section aria-label="Human output review" className="mt-3 grid gap-3 rounded border border-border bg-surface p-3 text-sm">
    <div className="flex items-start justify-between gap-3">
      <div><h3 className="font-medium">Review outputs</h3>
        <p className="text-xs text-muted">Compare complete outputs. Select one favorite, a tied subset, none acceptable, or skip.</p>
        <p className="mt-1 text-xs text-muted">{review.previouslyRevealed
          ? "Identities were revealed in an earlier saved review. Saving here records a new decision for this display version."
          : "Every saved decision, including skip, reveals identities. Leaving without saving keeps them hidden."}</p>
      </div>
      <button type="button" className={buttonClass} onClick={onClose}>Close review</button>
    </div>
    <p className="text-xs text-muted">{review.eligibleCount} eligible / {review.intendedCount} intended · {review.unavailableCount} unavailable</p>
    <div className="flex flex-wrap items-end gap-3">
      <label className="grid gap-1 text-xs">Candidate
        <select className="rounded border border-border bg-surface p-1.5" value={candidateId} onChange={(event) => { setCandidateId(event.target.value); setEvidence(null); }}>
          {review.candidates.map((item) => <option key={item.candidateId} value={item.candidateId}>Candidate {item.label}</option>)}
        </select>
      </label>
      <div role="tablist" aria-label="Document view" className="flex gap-1">
        {([ ["original", "Original"], ["revised", "Full revised output"], ["redline", "Text redline"] ] as const).map(([key, label]) =>
          <button key={key} type="button" role="tab" aria-selected={view === key} className={buttonClass} onClick={() => setView(key)}>{label}</button>)}
      </div>
    </div>
    {candidate?.notices.map((text, index) => <p key={index} className="text-xs text-warn">{text}</p>)}
    <p className="text-xs text-muted">Passive document display: scripts, external resources and navigation are blocked. Artifact text may itself disclose identity.</p>
    {document.isPending ? <p role="status">Loading complete document…</p> : null}
    {document.error ? <p role="alert" className="text-err">{document.error.message}</p> : null}
    {document.data !== undefined && !document.error ? <iframe key={`${candidateId}/${view}`} title={`Candidate ${candidate?.label} ${view} document`}
      srcDoc={document.data} sandbox="" referrerPolicy="no-referrer" className="h-[65vh] min-h-80 w-full rounded border border-border bg-white" /> : null}
    {!review.canReview ? <p role="status" className="text-muted">View access: documents are read-only. Edit access is required to save your own decision.</p> : null}
    <fieldset disabled={!review.canReview || save.isPending || reload.isPending} className="grid gap-2 border-t border-border pt-3">
      <legend className="px-1 font-medium">Your preference</legend>
      <div className="flex flex-wrap gap-3">
        {review.candidates.map((item) => <label key={item.candidateId} className="flex items-center gap-1.5">
          <input type="checkbox" checked={selected.includes(item.candidateId)} onChange={(event) => {
            setOutcome("preferred"); setSelected(event.target.checked ? [...selected, item.candidateId] : selected.filter((id) => id !== item.candidateId));
            setNotice("");
          }} />Candidate {item.label}
        </label>)}
      </div>
      <div className="flex flex-wrap gap-3">
        {([ ["preferred", "Prefer selected candidates (tie if multiple)"], ["none", "None acceptable"], ["skip", "Skip"] ] as const).map(([key, label]) =>
          <label key={key} className="flex items-center gap-1.5"><input type="radio" name={`outcome-${review.presentationId}`} checked={outcome === key} onChange={() => chooseOutcome(key)} />{label}</label>)}
      </div>
      <label className="grid gap-1">Notes (optional)<textarea value={notes} maxLength={16000} rows={3} className="rounded border border-border bg-surface p-2"
        onChange={(event) => { setNotes(event.target.value); setNotice(""); }} /></label>
      <button type="button" className={`${buttonClass} w-fit text-accent`} disabled={!canSave} onClick={record}>
        {save.isPending ? "Saving…" : review.decision ? "Save updated decision" : "Save decision and reveal identities"}
      </button>
    </fieldset>
    {save.error ? <p role="alert" className="text-err">{conflict ? "This review changed elsewhere. Your edits remain here. Reload the saved decision before saving again." : save.error.message}</p> : null}
    {conflict ? <button type="button" disabled={reload.isPending} className={`${buttonClass} w-fit`} onClick={() => reload.mutate()}>Reload saved decision</button> : null}
    {reload.error || reveal.error || exporting.error ? <p role="alert" className="text-err">{(reload.error ?? reveal.error ?? exporting.error)?.message}</p> : null}
    {notice ? <p role="status">{notice}</p> : null}
    {review.revealed && review.decision ? <section aria-label="Revealed evidence" className="grid gap-2 border-t border-border pt-3">
      <h4 className="font-medium">Saved {review.decision.outcome} · revision {review.decision.revision}</h4>
      {review.candidates.map((item) => {
        const identity = item.identity;
        const rawConfiguration = identity?.configuration;
        const configuration = rawConfiguration !== null && typeof rawConfiguration === "object" && !Array.isArray(rawConfiguration)
          ? rawConfiguration as Record<string, unknown> : {};
        const harness = typeof configuration.harness === "string" ? configuration.harness : null;
        const harnessVersion = typeof configuration.harness_version === "string" ? configuration.harness_version : null;
        const modelName = typeof configuration.resolved_model_name === "string" ? configuration.resolved_model_name
          : typeof configuration.model_name === "string" ? configuration.model_name : null;
        const modelProvider = typeof configuration.model_provider === "string" ? configuration.model_provider : null;
        const model = modelName && modelProvider && !modelName.startsWith(`${modelProvider}/`)
          ? `${modelProvider}/${modelName}` : modelName;
        const configurationDigest = typeof identity?.configuration_digest === "string" ? identity.configuration_digest.slice(0, 19) : null;
        return <div key={item.candidateId} className="grid gap-1">
          <span className="font-medium">Candidate {item.label}</span>
          <div aria-label={`Candidate ${item.label} execution identity`} className="flex flex-wrap gap-x-3 text-xs text-muted">
            {harness ? <span>Harness: {harness}{harnessVersion ? ` (${harnessVersion})` : ""}</span> : null}
            {model ? <span>Model: {model}</span> : null}
            {configurationDigest ? <span>Config: {configurationDigest}…</span> : null}
          </div>
          <details className="text-xs">
            <summary className="w-fit cursor-pointer">Execution details</summary>
            <pre className="overflow-auto whitespace-pre-wrap break-words">{JSON.stringify(identity, null, 2)}</pre>
          </details>
        </div>;
      })}
      <div className="flex gap-2"><button type="button" className={buttonClass} disabled={reveal.isPending} onClick={() => reveal.mutate(candidateId)}>Show explanations and provenance</button>
        <button type="button" className={buttonClass} disabled={exporting.isPending} onClick={() => exporting.mutate(undefined)}>Export review JSON</button></div>
      {evidence !== null ? <details className="text-xs">
        <summary className="w-fit cursor-pointer">Explanation and provenance details</summary>
        <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-words">{JSON.stringify(evidence, null, 2)}</pre>
      </details> : null}
    </section> : null}
    <section aria-label="Earlier review history" className="grid gap-2 border-t border-border pt-3">
      <button type="button" className={`${buttonClass} w-fit`} onClick={() => setShowHistory(!showHistory)}>{showHistory ? "Hide earlier reviews" : "Earlier reviews"}</button>
      {showHistory && history.isPending ? <p role="status">Loading earlier reviews…</p> : null}
      {showHistory && history.error ? <p role="alert">{history.error.message}</p> : null}
      {showHistory && history.data?.presentations.filter((item) => !item.isCurrentPolicy).map((item) => <div key={item.collectionId} className="grid gap-1 text-xs">
        <p>{item.decision ? `Saved ${item.decision.outcome} · revision ${item.revision}` : "Opened without a saved decision"} · earlier display version</p>
        {item.decision?.notes ? <p className="whitespace-pre-wrap">{item.decision.notes}</p> : null}
        {item.revealed ? <button type="button" className={`${buttonClass} w-fit`} disabled={exporting.isPending}
          onClick={() => exporting.mutate(item.collectionId)}>Export earlier review JSON</button> : null}
      </div>)}
      {showHistory && history.data && !history.data.presentations.some((item) => !item.isCurrentPolicy) ? <p className="text-xs text-muted">No earlier display versions.</p> : null}
    </section>
  </section>;
}
