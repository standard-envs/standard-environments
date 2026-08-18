import { cn } from "@/lib/utils";

/**
 * What a panel's numbers are actually made of.
 *
 * This exists because the principal will look at these surfaces and decide
 * what to build next, and a placeholder that reads as real would send that
 * decision the wrong way. Every diagnostics panel therefore says, in the same
 * place and the same shape, which of its content is measured and which is
 * waiting on something that does not exist yet.
 *
 * The rule the strip enforces: `awaiting` text names the missing INPUT, never
 * the missing feature. "L1–L3 need a hint sweep" tells a reader what to run;
 * "hint ladder incomplete" tells them nothing and reads like an apology.
 */
export type ProvenanceState = "measured" | "partial" | "awaiting";

const DOT: Record<ProvenanceState, string> = {
  measured: "bg-ok",
  partial: "bg-warn",
  awaiting: "bg-faint",
};

const LABEL: Record<ProvenanceState, string> = {
  measured: "measured",
  partial: "partly measured",
  awaiting: "not measured",
};

export interface ProvenanceProps {
  readonly state: ProvenanceState;
  /** What real data backs this panel. Omitted when nothing does. */
  readonly measured?: string;
  /** What is missing, named as the input needed to get it. */
  readonly awaiting?: string;
  readonly className?: string;
}

export function Provenance({ state, measured, awaiting, className }: ProvenanceProps) {
  return (
    <div
      className={cn(
        "flex flex-wrap items-baseline gap-x-2 gap-y-1 border-b border-border-soft bg-elev px-3.5 py-1.5 font-mono text-[10.5px]",
        className,
      )}
    >
      <span className="flex items-center gap-1.5 text-faint">
        <span className={cn("h-1.5 w-1.5 shrink-0 rounded-full", DOT[state])} aria-hidden />
        {LABEL[state]}
      </span>
      {measured ? <span className="text-muted">{measured}</span> : null}
      {awaiting ? (
        <>
          <span className="text-faint">·</span>
          <span className="text-faint">awaiting {awaiting}</span>
        </>
      ) : null}
    </div>
  );
}
