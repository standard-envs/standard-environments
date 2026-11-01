"use client";

import type { HumanReview } from "@/data/human-reviews-client";

export const buttonClass = "rounded border border-border px-3 py-1.5 text-xs disabled:opacity-40";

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
