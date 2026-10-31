"use client";

import { useLayoutEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiRequestError } from "@/data/client";
import {
  fetchHumanReview, fetchHumanReviewHistory, fetchHumanReviewDocument, fetchHumanReviewEvidence, fetchHumanReviewCandidateEvidence, openHumanReview, saveHumanReview,
  humanReviewKeys, type HumanReview, type HumanReviewDocument, type HumanReviewOutcome,
  type HumanReviewSave,
} from "@/data/human-reviews-client";

import { buttonClass, EarlierReviewHistory, RevealedReviewEvidence } from "./human-review-panels";

const IMAGE_DOCUMENT_UNAVAILABLE = "Images from another run owner are unavailable. The text redline remains available.";
const REVIEW_REVISION_LIMIT = "This review has reached its revision limit. Your saved history remains available.";

/** Recognize conflicts that require preparation rather than a saved-decision reload. */
function requiresPreparation(error: Error | null) {
  return error instanceof ApiRequestError && error.status === 409
    && /credential|display|prepared comparison|open your comparison/i.test(error.message);
}

/** An image refusal affects this document, not the current review display. */
function isImageDocumentRefusal(error: Error | null) {
  return error instanceof ApiRequestError && error.status === 409
    && error.message === IMAGE_DOCUMENT_UNAVAILABLE;
}

/** A capped presentation cannot accept another saved revision. */
function isRevisionLimit(error: Error | null) {
  return error instanceof ApiRequestError && error.status === 409
    && error.message === REVIEW_REVISION_LIMIT;
}

/** Display complete passive documents alongside host-owned categorical review controls. */
export function HumanReviewReader({ initialReview, devUserId, onSaved, onClose }: {
  initialReview: HumanReview; devUserId: string; onSaved: (review: HumanReview) => void; onClose: () => void;
}) {
  const [review, setReview] = useState(initialReview);
  const active = useRef(true);
  useLayoutEffect(() => {
    active.current = true;
    return () => { active.current = false; };
  }, []);
  /** Close immediately without cancelling an accepted server command. */
  function closeReview() { active.current = false; onClose(); }

  const queryClient = useQueryClient();
  const taskKey = humanReviewKeys.task(devUserId, review.groupId, review.taskId);
  const current = useQuery({
    queryKey: taskKey,
    queryFn: ({ signal }) => fetchHumanReview(review.groupId, review.taskId, signal),
    initialData: initialReview, staleTime: Infinity, retry: false, gcTime: 0, refetchOnWindowFocus: false,
  });
  const canReview = current.data.canReview;
  const [candidateId, setCandidateId] = useState(initialReview.candidates[0]?.candidateId ?? "");
  const [view, setView] = useState<HumanReviewDocument>("revised");
  const [selected, setSelected] = useState(initialReview.decision?.selectedCandidateIds ?? []);
  const [outcome, setOutcome] = useState<"preferred" | "none" | "skip">(
    initialReview.decision?.outcome === "none" || initialReview.decision?.outcome === "skip"
      ? initialReview.decision.outcome : "preferred",
  );
  const [notes, setNotes] = useState(initialReview.decision?.notes ?? "");
  const [notice, setNotice] = useState("");
  const [invalidDisplay, setInvalidDisplay] = useState(false);
  const [evidence, setEvidence] = useState<unknown>(null);
  const [showHistory, setShowHistory] = useState(false);
  const history = useQuery({
    queryKey: [...humanReviewKeys.task(devUserId, review.groupId, review.taskId), "history", review.collectionId],
    queryFn: ({ signal }) => fetchHumanReviewHistory(review.groupId, review.taskId, signal),
    enabled: showHistory, retry: false, gcTime: 0, refetchOnWindowFocus: false,
  });
  const saveIntent = useRef<{ body: string; key: string } | null>(null);
  const displayGeneration = useRef(0);
  const candidate = review.candidates.find((item) => item.candidateId === candidateId);
  /** Refresh closed completions without restoring private cache or reader state. */
  function acceptCompletion() {
    if (active.current) return true;
    void queryClient.invalidateQueries({ queryKey: taskKey, exact: true });
    void queryClient.invalidateQueries({ queryKey: humanReviewKeys.group(devUserId, review.groupId), exact: true });
    return false;
  }
  /** Adopt an explicit revision, retaining unsaved notes only when rebuilding its display. */
  function adopt(next: HumanReview, keepNotes = false) {
    displayGeneration.current += 1;
    queryClient.setQueryData(taskKey, next);
    setReview(next); setCandidateId((previous) => next.candidates.some((item) => item.candidateId === previous) ? previous : next.candidates[0]?.candidateId ?? ""); setSelected(next.decision?.selectedCandidateIds ?? []);
    setOutcome(next.decision?.outcome === "none" || next.decision?.outcome === "skip" ? next.decision.outcome : "preferred");
    if (!keepNotes) setNotes(next.decision?.notes ?? "");
    setEvidence(null); saveIntent.current = null; onSaved(next);
  }
  const save = useMutation({
    mutationFn: (input: HumanReviewSave) => saveHumanReview(review.groupId, review.taskId, input),
    onSuccess: (next) => { if (!acceptCompletion()) return; adopt(next); setNotice(`Saved revision ${next.revision}. Identities are revealed.`); },
    onError: (error) => {
      if (active.current && error instanceof ApiRequestError && error.status === 403) void current.refetch();
    },
  });
  const reload = useMutation({
    mutationFn: () => fetchHumanReview(review.groupId, review.taskId),
    onSuccess: (next) => { if (!acceptCompletion()) return; adopt(next); save.reset(); setNotice("Loaded the saved decision. Local edits were replaced."); },
  });
  const rebuild = useMutation({
    retry: false,
    mutationFn: async () => {
      const next = await openHumanReview(review.groupId, review.taskId);
      if (next.state !== "ready" || !next.presentationId || !next.isCurrentPolicy) {
        throw new Error(`Review display is unavailable (${next.state.replaceAll("_", " ")}).`);
      }
      return next;
    },
    onSuccess: (next) => {
      if (!acceptCompletion()) return;
      const keepNotes = notes !== (review.decision?.notes ?? "");
      void queryClient.resetQueries({ queryKey: [...taskKey, "document"] });
      void queryClient.resetQueries({ queryKey: [...taskKey, "history"] });
      adopt(next, keepNotes); save.reset(); reload.reset(); reveal.reset(); exporting.reset();
      setInvalidDisplay(false);
      setNotice(`Rebuilt the review display.${keepNotes ? " Unsaved notes were kept." : ""} Review the outputs before saving.`);
    },
    onError: (error) => {
      if (active.current && error instanceof ApiRequestError && error.status === 403) void current.refetch();
    },
  });
  const compatibleDisplay = review.presentationId !== null && review.state === "ready" && review.isCurrentPolicy
    && current.data.state === "ready" && current.data.isCurrentPolicy
    && review.collectionId === current.data.collectionId && review.presentationId === current.data.presentationId;
  const document = useQuery({
    queryKey: [...taskKey, "document", review.collectionId, review.presentationId, candidateId, view],
    queryFn: ({ signal }) => fetchHumanReviewDocument(review.groupId, review.taskId, candidateId, view, signal),
    enabled: candidate !== undefined && compatibleDisplay && !invalidDisplay && !rebuild.isPending && !rebuild.error && !requiresPreparation(current.error) && !requiresPreparation(save.error),
    retry: false, gcTime: 0, refetchOnWindowFocus: false,
  });
  const reveal = useMutation({
    mutationFn: ({ id }: { id: string; generation: number }) => fetchHumanReviewCandidateEvidence(review.groupId, review.taskId, id),
    onSuccess: (payload, { id, generation }) => { if (id === candidateId && generation === displayGeneration.current) setEvidence(payload); },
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
  const accessDenied = [current.error, document.error, reload.error, reveal.error, exporting.error, history.error]
    .some((error) => error instanceof ApiRequestError && [403, 404].includes(error.status))
    || [save.error, rebuild.error].some((error) => error instanceof ApiRequestError && error.status === 404);
  const currentExportError = exporting.variables === undefined || exporting.variables === review.collectionId ? exporting.error : null;
  const displayConflict = [current.error, reload.error, reveal.error, currentExportError]
    .some((error) => error instanceof ApiRequestError && error.status === 409)
    || (document.error instanceof ApiRequestError && document.error.status === 409 && !isImageDocumentRefusal(document.error))
    || requiresPreparation(save.error);
  if ((!compatibleDisplay || displayConflict) && !invalidDisplay) setInvalidDisplay(true);
  const needsRebuild = !compatibleDisplay || displayConflict || invalidDisplay || rebuild.isPending || rebuild.isError;
  const revisionLimit = isRevisionLimit(save.error);
  const conflict = !needsRebuild && save.error instanceof ApiRequestError && save.error.status === 409 && !revisionLimit;
  const canSave = review.presentationId !== null && !needsRebuild && canReview && !save.isPending && !reload.isPending && !current.isFetching && !conflict && !revisionLimit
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
    <button type="button" className={buttonClass} onClick={closeReview}>Close review</button>
  </section>;
  return <section aria-label="Human output review" className="mt-3 grid gap-3 rounded border border-border bg-surface p-3 text-sm">
    <div className="flex items-start justify-between gap-3">
      <div><h3 className="font-medium">Review outputs</h3>
        <p className="text-xs text-muted">Compare complete outputs. Select one favorite, a tied subset, none acceptable, or skip.</p>
        <p className="mt-1 text-xs text-muted">{review.previouslyRevealed
          ? "Identities were revealed in an earlier saved review. Saving here records a new decision for this display version."
          : "Every saved decision, including skip, reveals identities. Leaving without saving keeps them hidden."}</p>
      </div>
      <button type="button" className={buttonClass} onClick={closeReview}>Close review</button>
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
    {needsRebuild ? <div className="grid gap-2">
      <p role="status">This review display needs to be rebuilt before viewing documents or saving. Your unsaved notes remain here.</p>
      <button type="button" disabled={!canReview || rebuild.isPending || save.isPending || reload.isPending || current.isFetching}
        className={`${buttonClass} w-fit`} onClick={() => rebuild.mutate()}>{rebuild.isPending ? "Rebuilding review display…" : "Rebuild review display"}</button>
    </div> : null}
    {!needsRebuild && document.isPending ? <p role="status">Loading complete document…</p> : null}
    {current.error ? <p role="alert" className="text-err">{current.error.message}</p> : null}
    {document.error ? <p role="alert" className="text-err">{document.error.message}</p> : null}
    {document.data !== undefined && !document.error && !needsRebuild ? <iframe key={`${review.presentationId}/${candidateId}/${view}`} title={`Candidate ${candidate?.label} ${view} document`}
      srcDoc={document.data} sandbox="" referrerPolicy="no-referrer" className="h-[65vh] min-h-80 w-full rounded border border-border bg-white" /> : null}
    {!canReview ? <p role="status" className="text-muted">View access: documents are read-only. Edit access is required to save your own decision.</p> : null}
    <fieldset disabled={!canReview || needsRebuild || save.isPending || reload.isPending || current.isFetching} className="grid gap-2 border-t border-border pt-3">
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
    {reload.error || rebuild.error || reveal.error || exporting.error ? <p role="alert" className="text-err">{(rebuild.error ?? reload.error ?? reveal.error ?? exporting.error)?.message}</p> : null}
    {notice ? <p role="status">{notice}</p> : null}
    {!needsRebuild ? <RevealedReviewEvidence review={review} evidence={evidence} revealing={reveal.isPending} exporting={exporting.isPending}
      onReveal={() => reveal.mutate({ id: candidateId, generation: displayGeneration.current })} onExport={() => exporting.mutate(undefined)} /> : null}
    <EarlierReviewHistory showHistory={showHistory} pending={history.isPending} error={history.error} data={history.data}
      exporting={exporting.isPending} onToggle={() => setShowHistory(!showHistory)} onExport={(collectionId) => exporting.mutate(collectionId)} />
  </section>;
}
