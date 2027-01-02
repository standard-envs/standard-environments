"use client";

import { useLayoutEffect, useMemo, useRef, useState } from "react";
import { queryOptions, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiRequestError } from "@/data/client";
import { invalidatePreferenceReads } from "@/data/runs-hooks";
import { markRedline, type MarkedRedline } from "@/lib/document-redline";
import {
  fetchHumanReview, fetchHumanReviewDocument, fetchHumanReviewEvidence, fetchHumanReviewCandidateEvidence, openHumanReview,
  saveHumanReview,
  humanReviewKeys, type HumanReview, type HumanReviewDocument, type HumanReviewOutcome,
  type HumanReviewSave,
} from "@/data/human-reviews-client";
import { pillTabClass, tabListKeyDown } from "@/lib/tabs";
import { cn } from "@/lib/utils";

import { buttonClass, RevealedReviewEvidence } from "./human-review-panels";

/** The task versions a saved decision showed, or every version in the round. */
function savedVersions(review: HumanReview): string[] {
  const saved = review.decision?.shownTaskIds ?? [];
  return saved.length ? saved : [...new Set(review.candidates.map((item) => item.taskId))];
}

/** Say *count* words, singular for one. */
function wordCount(count: number): string {
  return `${count} word${count === 1 ? "" : "s"}`;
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
  // A later finish can start a newer round; this one's presentation can no longer save.
  const superseded = current.data.collectionId !== review.collectionId;
  const [candidateId, setCandidateId] = useState(initialReview.candidates[0]?.candidateId ?? "");
  const [view, setView] = useState<HumanReviewDocument>("revised");
  const [selected, setSelected] = useState(initialReview.decision?.selectedCandidateIds ?? []);
  const [outcome, setOutcome] = useState<"preferred" | "none" | "skip">(
    initialReview.decision?.outcome === "none" || initialReview.decision?.outcome === "skip"
      ? initialReview.decision.outcome : "preferred",
  );
  const [notes, setNotes] = useState(initialReview.decision?.notes ?? "");
  const [shown, setShown] = useState(() => savedVersions(initialReview));
  const [notice, setNotice] = useState("");
  const [evidence, setEvidence] = useState<unknown>(null);
  const saveIntent = useRef<{ body: string; key: string } | null>(null);
  // One round spans the task's versions, oldest first; the reviewer shows any set of them.
  const versions = [...new Map(review.candidates.map((item) => [item.taskId, item.version])).entries()]
    .sort((left, right) => left[1] - right[1]);
  const visible = review.candidates.filter((item) => shown.includes(item.taskId));
  const candidate = visible.find((item) => item.candidateId === candidateId) ?? visible[0];
  const activeId = candidate?.candidateId ?? "";
  // Picks of a hidden version are kept for when it is shown again, but never saved.
  const chosen = selected.filter((id) => visible.some((item) => item.candidateId === id));
  /** Name a candidate with its version once the round holds more than one. */
  const name = (item: HumanReview["candidates"][number]) =>
    versions.length > 1 ? `Candidate ${item.label} · v${item.version}` : `Candidate ${item.label}`;
  /** Refresh closed completions without restoring private cache or reader state. */
  function acceptCompletion() {
    if (active.current) return true;
    void queryClient.invalidateQueries({ queryKey: taskKey, exact: true });
    return false;
  }
  /** Adopt a saved revision and clear edits made against the previous one. */
  function adopt(next: HumanReview) {
    // A replayed save answers from its own, older round; the task view keeps the newest.
    if ((next.roundNumber ?? 1) >= (current.data.roundNumber ?? 1)) queryClient.setQueryData(taskKey, next);
    if (next.presentationId !== review.presentationId) setCandidateId(next.candidates[0]?.candidateId ?? "");
    setReview(next); setSelected(next.decision?.selectedCandidateIds ?? []); setShown(savedVersions(next));
    setOutcome(next.decision?.outcome === "none" || next.decision?.outcome === "skip" ? next.decision.outcome : "preferred");
    setNotes(next.decision?.notes ?? "");
    setEvidence(null); saveIntent.current = null; onSaved(next);
  }
  const save = useMutation({
    mutationFn: (input: HumanReviewSave) => saveHumanReview(review.groupId, review.taskId, input),
    onSuccess: (next) => {
      void invalidatePreferenceReads(queryClient);
      if (!acceptCompletion()) return; adopt(next); setNotice(`Saved revision ${next.revision}. Identities are revealed.`);
    },
    onError: (error) => {
      if (active.current && error instanceof ApiRequestError && error.status === 403) void current.refetch();
    },
  });
  // Opening reuses this reviewer's presentation, or makes one on a newer round. The
  // reader is Edit-only (the run menu opens it only for Edit, never View), so losing
  // Edit closes it here instead of a GET reload leaving it open.
  const reload = useMutation({
    mutationFn: () => openHumanReview(review.groupId, review.taskId),
    onSuccess: (next) => {
      if (!acceptCompletion()) return;
      const opened = next.collectionId !== review.collectionId;
      // adopt() hands the opened round to onSaved; the dialog's parent takes it while its
      // open review is still the one this reader held, so the header follows the round.
      adopt(next); save.reset();
      setNotice(opened ? `Opened round ${next.roundNumber ?? 1}.` : "Loaded the saved decision. Local edits were replaced.");
    },
  });
  /** Read one frozen document of the candidate shown, when *enabled*. */
  const documentQuery = (kind: HumanReviewDocument, enabled: boolean) => queryOptions({
    queryKey: humanReviewKeys.document(devUserId, review.collectionId, review.presentationId, activeId, kind),
    queryFn: ({ signal }) => fetchHumanReviewDocument(review.groupId, review.taskId, activeId, kind, signal),
    enabled: enabled && candidate !== undefined && review.presentationId !== null,
    retry: false, gcTime: 0, refetchOnWindowFocus: false,
  });
  // Redline marks the revised page against the original; the frozen text redline is its fallback.
  const redline = view === "redline";
  const page = useQuery(documentQuery(redline ? "revised" : view, true));
  const before = useQuery(documentQuery("original", redline));
  const marking = useMemo((): { marked?: MarkedRedline | null; failed?: boolean } => {
    if (!redline || page.data === undefined || before.data === undefined) return {};
    // A page too large to mark in this browser falls back like one with no text.
    try { return { marked: markRedline(before.data, page.data) }; } catch { return { marked: null, failed: true }; }
  }, [redline, page.data, before.data]);
  const marked = marking.marked;
  const textRedline = useQuery(documentQuery("redline", marked === null));
  const displayed = redline ? marked?.html ?? textRedline.data : page.data;
  const documentError = page.error ?? (redline ? before.error ?? textRedline.error : null);
  const documentPending = page.isPending || (redline && (before.isPending || (marked === null && textRedline.isPending)));
  const reveal = useMutation({
    mutationFn: (id: string) => fetchHumanReviewCandidateEvidence(review.groupId, review.taskId, id),
    onSuccess: (payload, id) => { if (id === activeId) setEvidence(payload); },
  });
  const exporting = useMutation({
    // The round this reader holds, which a newer round may have superseded.
    mutationFn: () => fetchHumanReviewEvidence(review.groupId, review.taskId, "export", review.collectionId),
    onSuccess: (payload) => {
      if (!active.current) return;
      const url = URL.createObjectURL(new Blob([JSON.stringify(payload, null, 2) + "\n"], { type: "application/json" }));
      const link = window.document.createElement("a"); link.href = url;
      link.download = `human-review-${review.taskId}-${payload.collection_id}.json`; link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    },
  });
  const accessDenied = [current.error, documentError, reload.error, reveal.error, exporting.error]
    .some((error) => error instanceof ApiRequestError && [403, 404].includes(error.status))
    || (save.error instanceof ApiRequestError && save.error.status === 404);
  const conflict = save.error instanceof ApiRequestError && save.error.status === 409;
  const choice: HumanReviewOutcome = outcome === "preferred" ? chosen.length === 1 ? "favorite" : "tie" : outcome;
  const input = { presentationId: review.presentationId!, expectedRevision: review.revision, outcome: choice,
    selectedCandidateIds: outcome === "preferred" ? chosen : [], notes,
    shownTaskIds: versions.map(([taskId]) => taskId).filter((taskId) => shown.includes(taskId)) };
  const body = JSON.stringify(input);
  // A superseded round takes no new decision, since the server saves only on the newest
  // round; the one retry it takes is the same save whose reply was lost, which it replays.
  const lostReply = save.isError && !conflict && save.variables !== undefined
    && JSON.stringify({ ...save.variables, idempotencyKey: undefined }) === body;
  const canSave = review.presentationId !== null && canReview && (!superseded || lostReply) && !save.isPending && !reload.isPending && !current.isFetching && !conflict
    && (outcome !== "preferred" || chosen.length > 0);
  /** Reuse the same idempotency key when an identical save is retried after a transport failure. */
  function record() {
    if (!canSave) return;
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
        <p className="mt-1 text-xs text-muted">Every saved decision, including skip, reveals identities. Leaving without saving keeps them hidden.</p>
      </div>
      <button type="button" className={buttonClass} onClick={closeReview}>Close review</button>
    </div>
    <p className="text-xs text-muted">{review.eligibleCount} eligible / {review.intendedCount} intended · {review.unavailableCount} unavailable</p>
    {versions.length > 1 ? <fieldset className="flex flex-wrap items-center gap-3 text-xs">
      <legend className="mb-1 text-muted">Task versions shown</legend>
      {versions.map(([taskId, version]) => {
        const on = shown.includes(taskId);
        const count = review.candidates.filter((item) => item.taskId === taskId).length;
        return <label key={taskId} className="flex items-center gap-1.5">
          <input type="checkbox" checked={on} disabled={on && shown.length === 1} onChange={() => {
            setShown(on ? shown.filter((id) => id !== taskId) : [...shown, taskId]); setEvidence(null); setNotice("");
          }} />v{version} ({count} {count === 1 ? "output" : "outputs"})
        </label>;
      })}
    </fieldset> : null}
    <div className="flex flex-wrap items-end gap-3">
      <label className="grid gap-1 text-xs">Candidate
        <select className="rounded border border-border bg-surface p-1.5" value={activeId} onChange={(event) => { setCandidateId(event.target.value); setEvidence(null); }}>
          {visible.map((item) => <option key={item.candidateId} value={item.candidateId}>{name(item)}</option>)}
        </select>
      </label>
      <div role="tablist" aria-label="Document view" onKeyDown={tabListKeyDown} className="flex gap-1">
        {([ ["original", "Original"], ["revised", "Full revised output"], ["redline", "Redline"] ] as const).map(([key, label]) =>
          <button key={key} type="button" role="tab" aria-selected={view === key} tabIndex={view === key ? 0 : -1}
            className={cn("rounded px-3 py-1.5 text-xs", pillTabClass(view === key))} onClick={() => setView(key)}>{label}</button>)}
      </div>
    </div>
    {candidate?.notices.map((text, index) => <p key={index} className="text-xs text-warn">{text}</p>)}
    <p className="text-xs text-muted">Passive document display: scripts, external resources and navigation are blocked. Artifact text may itself disclose identity.</p>
    {marked ? <p className="text-xs text-muted">
      Changes from the original, on the revised page: <ins className="rounded bg-[#aceebb] px-0.5 text-[#1f2328] no-underline">added</ins> and <del className="rounded bg-[#ffcecb] px-0.5 text-[#1f2328]">removed</del> text
      ({wordCount(marked.added)} added, {wordCount(marked.removed)} removed). Text only: a changed image, chart or diagram label, link target, style or spacing is not marked.
    </p> : null}
    {redline && marked === null ? <p className="text-xs text-muted">{marking.failed
      ? "This page could not be marked, so this is the text redline."
      : "A document has no page text to mark, so this is the text redline."}</p> : null}
    {documentPending ? <p role="status">Loading complete document…</p> : null}
    {current.error ? <p role="alert" className="text-err">{current.error.message}</p> : null}
    {documentError ? <p role="alert" className="text-err">{documentError.message}</p> : null}
    {displayed !== undefined && !documentError ? <iframe key={`${review.presentationId}/${activeId}/${view}`} title={`Candidate ${candidate?.label} ${view} document`}
      srcDoc={displayed} sandbox="" referrerPolicy="no-referrer" className="h-[65vh] min-h-80 w-full rounded border border-border bg-white" /> : null}
    {!canReview ? <p role="status" className="text-muted">View access: documents are read-only. Edit access is required to save your own decision.</p> : null}
    <fieldset disabled={!canReview || save.isPending || reload.isPending || current.isFetching} className="grid gap-2 border-t border-border pt-3">
      <legend className="px-1 font-medium">Your preference</legend>
      <div className="flex flex-wrap gap-3">
        {visible.map((item) => <label key={item.candidateId} className="flex items-center gap-1.5">
          <input type="checkbox" checked={selected.includes(item.candidateId)} onChange={(event) => {
            setOutcome("preferred"); setSelected(event.target.checked ? [...selected, item.candidateId] : selected.filter((id) => id !== item.candidateId));
            setNotice("");
          }} />{name(item)}
        </label>)}
      </div>
      <div className="flex flex-wrap gap-3">
        {([ ["preferred", "Prefer selected candidates (tie if multiple)"], ["none", "None acceptable"], ["skip", "Skip"] ] as const).map(([key, label]) =>
          <label key={key} className="flex items-center gap-1.5"><input type="radio" name={`outcome-${review.presentationId}`} checked={outcome === key} onChange={() => chooseOutcome(key)} />{label}</label>)}
      </div>
      <label className="grid gap-1">Notes (optional)<textarea value={notes} rows={3} className="rounded border border-border bg-surface p-2"
        onChange={(event) => { setNotes(event.target.value); setNotice(""); }} /></label>
      <button type="button" className={`${buttonClass} w-fit text-accent`} disabled={!canSave} onClick={record}>
        {save.isPending ? "Saving…" : review.decision ? "Save updated decision" : "Save decision and reveal identities"}
      </button>
    </fieldset>
    {save.error ? <p role="alert" className="text-err">{conflict ? "This review changed elsewhere. Your edits remain here. Reload the saved decision before saving again." : save.error.message}</p> : null}
    {conflict && !superseded ? <button type="button" disabled={reload.isPending} className={`${buttonClass} w-fit`} onClick={() => reload.mutate()}>Reload saved decision</button> : null}
    {superseded ? <p role="status" className="text-warn">Round {current.data.roundNumber ?? 1} of this comparison is ready. Decisions on this round can no longer be saved.</p> : null}
    {superseded && canReview ? <button type="button" disabled={reload.isPending} className={`${buttonClass} w-fit`} onClick={() => reload.mutate()}>Open round {current.data.roundNumber ?? 1}</button> : null}
    {reload.error || reveal.error || exporting.error ? <p role="alert" className="text-err">{(reload.error ?? reveal.error ?? exporting.error)?.message}</p> : null}
    {notice ? <p role="status">{notice}</p> : null}
    <RevealedReviewEvidence review={review} evidence={evidence} revealing={reveal.isPending} exporting={exporting.isPending}
      onReveal={() => reveal.mutate(activeId)} onExport={() => exporting.mutate()} />
  </section>;
}
