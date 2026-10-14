"use client";

/**
 * Failure-mode analysis (SPEC §8.4d, D18).
 *
 * The surface has one job beyond showing numbers: keeping a *derived fact*
 * and a *pending analysis* visually distinct. "The model was weak" and "your
 * rubric is wrong" stop looking alike only if the page never lets a
 * plausible-sounding guess wear the same styling as a measurement, so
 * anything the analyzer still owes is drawn as an outline with no content
 * rather than as prose we could have written and did not.
 */

import { Fragment, useMemo, useState } from "react";

import { Chip, Glyph } from "@/components/ui/chip";
import { Provenance } from "@/components/ui/provenance";
import {
  analyzeFailures,
  ATTRIBUTION_TAXONOMY,
  type AttributionBucket,
  type AttributionSignal,
  type CriterionAgreement,
  type FailureAnalysis,
  type TrialOutcome,
} from "@/lib/failure-modes";
import { deriveVerdict, presentGate } from "@/lib/verifier";
import { displayModelName } from "@/lib/self-hosted";
import { cn } from "@/lib/utils";

import type { ModuleProps } from "../types";
import type { FailureModesConfig } from "./manifest";

type Props = ModuleProps<FailureModesConfig, "taskTrials" | "validityGate", never>;

const BUCKET_TONE: Record<AttributionBucket, "err" | "ok" | "warn" | "neutral"> = {
  task: "err",
  agent: "ok",
  harness: "warn",
  undetermined: "neutral",
};

const BUCKET_LABEL: Record<AttributionBucket, string> = {
  task: "task",
  agent: "agent",
  harness: "harness",
  undetermined: "undetermined",
};

export default function FailureModes({ config, data }: Props) {
  const analysis = useMemo<FailureAnalysis>(() => {
    const outcomes: TrialOutcome[] = data.taskTrials.trials.map((trial) => ({
      trialId: trial.trialId,
      agent: trial.agent,
      model: trial.model,
      verdict: deriveVerdict(trial.reward, trial.rewardDetails),
      exceptionType: trial.exceptionType,
    }));

    const gate = presentGate(data.validityGate);
    const oracle = gate.rungs.find((r) => r.id === "oracle");

    return analyzeFailures(
      { taskName: data.taskTrials.taskName, oracleStatus: oracle?.status ?? "not_run" },
      outcomes,
    );
  }, [data.taskTrials, data.validityGate]);

  const signals = config.showPending
    ? analysis.signals
    : analysis.signals.filter((s) => s.basis === "derived");

  const derived = analysis.signals.filter((s) => s.basis === "derived").length;
  const pending = analysis.signals.filter((s) => s.basis === "needs-analysis").length;

  return (
    <div>
      <Provenance
        state={derived === 0 ? "awaiting" : pending > 0 ? "partial" : "measured"}
        measured={
          derived > 0
            ? `${derived} finding${derived === 1 ? "" : "s"} derived from ${analysis.gradedTrials} graded trial${analysis.gradedTrials === 1 ? "" : "s"}`
            : undefined
        }
        awaiting={
          pending > 0
            ? `the failure-mode analyzer (${pending} finding${pending === 1 ? "" : "s"} it owes)`
            : derived === 0
              ? "graded trials for this task"
              : undefined
        }
      />

      <header className="border-b border-border-soft px-3.5 py-3">
        <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1.5 font-mono text-[11.5px]">
          <Stat label="graded trials" value={String(analysis.gradedTrials)} />
          <Stat label="agents" value={analysis.agents.join(", ") || "—"} />
          <Stat label="voids" value={String(analysis.voids.length)} />
          <Discrimination value={analysis.discrimination} />
        </div>

        <p className="mt-2 text-[12px] leading-relaxed text-muted">
          The discriminator is cross-model agreement. Several agents failing the{" "}
          <em>same</em> criterion is a shape the task owns; failing different criteria is
          capability, and means the task is working.
        </p>
      </header>

      <section>
        {signals.map((signal) => (
          <Signal key={signal.code} signal={signal} />
        ))}
        {signals.length === 0 ? (
          <p className="px-3.5 py-8 text-center text-[12.5px] text-faint">
            No trials graded for this task yet — nothing to attribute.
          </p>
        ) : null}
      </section>

      {config.showMatrix && analysis.agreement.length > 0 ? (
        <AgreementMatrix agreement={analysis.agreement} agents={analysis.agents} />
      ) : null}

      {config.showTaxonomy ? <Taxonomy /> : null}
    </div>
  );
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-baseline gap-1.5">
      <span className="text-faint">{label}</span>
      <span className="font-medium">{value}</span>
    </div>
  );
}

/**
 * Discrimination — how well this task separates stronger from weaker models.
 *
 * `null` is rendered as a reason, not as a blank: one agent cannot disagree
 * with itself, and a number there would be a fabrication.
 */
function Discrimination({ value }: { value: number | null }) {
  if (value === null) {
    return (
      <div className="flex items-baseline gap-1.5">
        <span className="text-faint">discrimination</span>
        <span className="text-faint">needs ≥2 agents</span>
      </div>
    );
  }

  return (
    <div className="flex items-baseline gap-1.5">
      <span className="text-faint">discrimination</span>
      <span className={cn("font-medium", value === 0 ? "text-err" : "text-text")}>
        {value.toFixed(2)}
      </span>
      <span className="h-[3px] w-[52px] self-center overflow-hidden rounded-[3px] bg-elev2">
        <i
          className={cn("block h-full", value === 0 ? "bg-err" : "bg-accent")}
          style={{ width: `${Math.max(value * 100, value === 0 ? 100 : 0)}%` }}
        />
      </span>
    </div>
  );
}

/* ── one signal ───────────────────────────────────────────────────────── */

function Signal({ signal }: { signal: AttributionSignal }) {
  const pending = signal.basis === "needs-analysis";

  return (
    <article
      className={cn(
        "border-b border-border-soft px-3.5 py-3",
        pending && "border-dashed bg-elev/40",
      )}
    >
      <div className="flex flex-wrap items-center gap-2">
        <Chip tone={BUCKET_TONE[signal.bucket]}>{BUCKET_LABEL[signal.bucket]}</Chip>
        <span className="text-[12.5px] font-medium">{signal.title}</span>
        <div className="flex-1" />
        <span className="font-mono text-[10px] text-faint">{signal.code}</span>
      </div>

      {pending ? (
        <div className="mt-2 flex items-start gap-2.5 rounded-[var(--radius)] border border-dashed border-border px-2.5 py-2">
          <Glyph tone="faint" className="mt-px h-4 w-4 rounded-[4px] text-[10px]">
            ?
          </Glyph>
          <p className="text-[12px] leading-relaxed text-faint">
            Not derivable from artifacts. Naming the mode and proposing a remediation needs the
            task bundle read alongside the trajectories — the LLM pass described in §8.4i, which
            is not built. Nothing is guessed here on purpose.
          </p>
        </div>
      ) : (
        <p className="mt-1.5 text-[12px] leading-relaxed text-muted">{signal.evidence}</p>
      )}
    </article>
  );
}

/* ── the criterion × agent matrix ─────────────────────────────────────── */

/**
 * The discriminator, drawn.
 *
 * A row of all-✗ is the task-attributable shape; a mixed row is capability.
 * Seeing them stacked is the whole argument of §8.4d in one glance, which no
 * amount of per-trial score reporting conveys.
 */
function AgreementMatrix({
  agreement,
  agents,
}: {
  agreement: readonly CriterionAgreement[];
  agents: readonly string[];
}) {
  const [expanded, setExpanded] = useState<string | null>(null);

  return (
    <section>
      <header className="flex items-center gap-2 border-y border-border-soft bg-elev px-3.5 py-2">
        <h3 className="section-label">cross-model agreement</h3>
        <span className="font-mono text-[10.5px] text-faint">
          {agreement.length} criteria × {agents.length} agent{agents.length === 1 ? "" : "s"}
        </span>
      </header>

      {/* Wide content scrolls in its own box; the page never scrolls sideways. */}
      <div className="overflow-x-auto">
        <table className="w-full min-w-[420px] border-collapse">
          <thead>
            <tr className="border-b border-border-soft">
              <th className="px-3.5 py-1.5 text-left font-mono text-[10.5px] font-normal text-faint">
                criterion
              </th>
              {agents.map((agent) => (
                <th
                  key={agent}
                  className="px-2 py-1.5 text-center font-mono text-[10.5px] font-normal text-faint"
                >
                  {agent}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {agreement.map((criterion) => {
              const open = expanded === criterion.id;
              return (
                /* Keyed on the Fragment, not the rows: a criterion renders as
                   two sibling <tr>s when expanded, and React needs the key on
                   the single element it reconciles. */
                <Fragment key={criterion.id}>
                  <tr
                    onClick={() => setExpanded(open ? null : criterion.id)}
                    className={cn(
                      "cursor-pointer border-b border-border-soft hover:bg-elev",
                      criterion.unanimousFailure && "bg-err-dim",
                      criterion.discriminating && "bg-ok-dim",
                    )}
                  >
                    <td className="max-w-0 px-3.5 py-2">
                      <div className="truncate text-[12px]">{criterion.label}</div>
                      <div className="truncate font-mono text-[10px] text-faint">
                        {criterion.unanimousFailure
                          ? "every agent failed — task-shaped"
                          : criterion.discriminating
                            ? "agents disagreed — capability"
                            : "every agent passed — no ranking information"}
                      </div>
                    </td>
                    {agents.map((agent) => {
                      const outcome = criterion.outcomes.find((o) => o.agent === agent);
                      return (
                        <td key={agent} className="px-2 py-2 text-center">
                          {outcome ? (
                            <span
                              className={cn(
                                "font-mono text-[12px] font-semibold",
                                outcome.passed ? "text-ok" : "text-err",
                              )}
                            >
                              {outcome.passed ? "✓" : "✗"}
                            </span>
                          ) : (
                            <span className="font-mono text-[12px] text-faint">·</span>
                          )}
                        </td>
                      );
                    })}
                  </tr>
                  {open ? (
                    <tr className="border-b border-border-soft">
                      <td colSpan={agents.length + 1} className="px-3.5 py-2.5">
                        {criterion.outcomes.map((outcome) => (
                          <div key={outcome.trialId} className="mb-2 last:mb-0">
                            <div className="font-mono text-[10.5px] text-faint">
                              {outcome.agent}
                              {outcome.model ? ` · ${displayModelName(outcome.model)}` : ""} ·{" "}
                              {outcome.score.toFixed(1)}
                            </div>
                            {outcome.reasoning ? (
                              <p className="mt-0.5 text-[12px] leading-relaxed text-muted">
                                {outcome.reasoning}
                              </p>
                            ) : null}
                          </div>
                        ))}
                      </td>
                    </tr>
                  ) : null}
                </Fragment>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}

/* ── the taxonomy legend ──────────────────────────────────────────────── */

function Taxonomy() {
  const [open, setOpen] = useState(false);

  return (
    <section className="px-3.5 py-3">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="section-label hover:text-muted"
      >
        attribution taxonomy {open ? "▾" : "▸"}
      </button>

      {open ? (
        <div className="mt-2.5 grid gap-2.5 sm:grid-cols-3">
          {ATTRIBUTION_TAXONOMY.map((bucket) => (
            <div
              key={bucket.bucket}
              className="rounded-[var(--radius)] border border-border bg-elev px-2.5 py-2"
            >
              <div className="flex items-center gap-1.5">
                <Chip tone={BUCKET_TONE[bucket.bucket]}>{BUCKET_LABEL[bucket.bucket]}</Chip>
              </div>
              <p className="mt-1.5 font-mono text-[10.5px] text-faint">{bucket.action}</p>
              <ul className="mt-1.5 space-y-1 text-[11.5px] leading-snug text-muted">
                {bucket.modes.map((mode) => (
                  <li key={mode}>· {mode}</li>
                ))}
              </ul>
            </div>
          ))}
        </div>
      ) : null}
    </section>
  );
}
