"use client";

import type { HumanReview, fetchHumanReviewHistory } from "@/data/human-reviews-client";

export const buttonClass = "rounded border border-border px-3 py-1.5 text-xs disabled:opacity-40";

type ReviewHistory = Awaited<ReturnType<typeof fetchHumanReviewHistory>>;

/** Show execution identities and provenance after a persisted decision. */
export function RevealedReviewEvidence({ review, evidence, revealing, exporting, onReveal, onExport }: {
  review: HumanReview; evidence: unknown; revealing: boolean; exporting: boolean;
  onReveal: () => void; onExport: () => void;
}) {
  if (!review.revealed || !review.decision) return null;
  return <section aria-label="Revealed evidence" className="grid gap-2 border-t border-border pt-3">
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
      <div className="flex gap-2"><button type="button" className={buttonClass} disabled={revealing} onClick={() => onReveal()}>Show explanations and provenance</button>
        <button type="button" className={buttonClass} disabled={exporting} onClick={() => onExport()}>Export review JSON</button></div>
      {evidence !== null ? <details className="text-xs">
        <summary className="w-fit cursor-pointer">Explanation and provenance details</summary>
        <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-words">{JSON.stringify(evidence, null, 2)}</pre>
      </details> : null}
  </section>;
}

/** Show earlier decisions without requesting their obsolete documents. */
export function EarlierReviewHistory({ showHistory, pending, error, data, exporting, onToggle, onExport }: {
  showHistory: boolean; pending: boolean; error: Error | null; data: ReviewHistory | undefined;
  exporting: boolean; onToggle: () => void; onExport: (collectionId: string) => void;
}) {
  return <section aria-label="Earlier review history" className="grid gap-2 border-t border-border pt-3">
      <button type="button" className={`${buttonClass} w-fit`} onClick={() => onToggle()}>{showHistory ? "Hide earlier reviews" : "Earlier reviews"}</button>
      {showHistory && pending ? <p role="status">Loading earlier reviews…</p> : null}
      {showHistory && error ? <p role="alert">{error.message}</p> : null}
      {showHistory && data?.presentations.filter((item) => !item.isCurrentPolicy).map((item) => <div key={item.collectionId} className="grid gap-1 text-xs">
        <p>{item.decision ? `Saved ${item.decision.outcome} · revision ${item.revision}` : "Opened without a saved decision"} · earlier display version</p>
        {item.decision?.notes ? <p className="whitespace-pre-wrap">{item.decision.notes}</p> : null}
        {item.revealed ? <button type="button" className={`${buttonClass} w-fit`} disabled={exporting}
          onClick={() => onExport(item.collectionId)}>Export earlier review JSON</button> : null}
      </div>)}
      {showHistory && data && !data.presentations.some((item) => !item.isCurrentPolicy) ? <p className="text-xs text-muted">No earlier display versions.</p> : null}
    </section>;
}
