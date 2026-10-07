"use client";

/**
 * The verifier panel (SPEC §5.2, §3.4, §8.4i phase 2).
 *
 * Two things stacked, in the order a reader needs them:
 *
 *   1. **The gate ladder.** Whether this task is gradeable at all. It comes
 *      first because a score below an unproven oracle is not interpretable —
 *      SPEC §8.4e is explicit that nothing above that rung can be read.
 *   2. **The verdict.** Per-criterion outcomes with the judge's reasoning,
 *      which is the part §8.4a says "people most need to see and least
 *      expect": a rubric rendered as the reward dimensions it actually is.
 */

import { useState } from "react";

import { Chip, Glyph } from "@/components/ui/chip";
import { EntityChip } from "@/components/ui/entity-chip";
import { Provenance } from "@/components/ui/provenance";
import {
  deriveVerdict,
  GATE_OUTCOME_TONE,
  presentGate,
  type DerivedCriterion,
  type DerivedDimension,
  type GateRung,
} from "@/lib/verifier";
import { cn } from "@/lib/utils";

import type { ModuleProps } from "../types";
import type { VerifierPanelConfig } from "./manifest";

type Props = ModuleProps<VerifierPanelConfig, "verifier" | "validityGate", "task.runGate">;

export default function VerifierPanel({ config, data, actions }: Props) {
  const [gateQueued, setGateQueued] = useState(false);
  const [gateError, setGateError] = useState<string | null>(null);
  const verdict = deriveVerdict(
    data.verifier.reward,
    data.verifier.rewardDetails,
    data.verifier.scoreReason ?? null,
  );
  const notJudged = data.verifier.exceptionType === null &&
    (verdict.reward === null || verdict.reward === 0) &&
    (verdict.dimensions.length > 0
      ? verdict.dimensions.every((dimension) => dimension.notJudged)
      : data.verifier.scoreReason === "no_answer");
  const gate = presentGate(data.validityGate);
  const voided = data.verifier.reward === null && data.verifier.exceptionType !== null;

  const gateRan = gate.outcome !== null && gate.outcome !== "not_run";
  // A task's own reward-details.json is graded evidence too (Codex P2, PR 415 r4).
  const detailedNames = new Set(verdict.dimensions.map((dimension) => dimension.name));
  const reportedDimensions = Object.entries(data.verifier.reward ?? {}).filter(
    ([name]) => name !== "reward" && !detailedNames.has(name),
  );
  const graded = verdict.hasDetails || verdict.foreignDetails || reportedDimensions.length > 0;
  // A score with no details file is still a graded trial; only the details are missing.
  const scoreOnly = !graded && !voided && !notJudged && verdict.reward !== null;

  return (
    <div>
      <Provenance
        state={
          graded && gateRan ? "measured" : graded || scoreOnly ? "partial" : "awaiting"
        }
        measured={
          verdict.hasDetails
            ? `reward-details.json · ${verdict.criteriaCount} criteria${gateRan ? " · server validity-gate row" : ""}`
            : verdict.foreignDetails
              ? `reward-details.json · task-specific report${gateRan ? " · server validity-gate row" : ""}`
              : reportedDimensions.length > 0
                ? "reward.json · reported dimensions"
                : scoreOnly
                  ? "reward.json · one score"
                  : undefined
        }
        awaiting={
          scoreOnly
            ? "per-criterion details"
            : !graded
              ? "a graded trial for this run"
              : gateRan
              ? undefined
              : "a validity-gate run for this task"
        }
      />

      {/* The headline. A void trial gets a dash, never a zero (SPEC R9). */}
      <header className="flex items-start gap-4 border-b border-border-soft px-3.5 py-3.5">
        <div>
          {/* Named, because "—" and "1.00" are otherwise indistinguishable from
              the rung scores below them to a screen reader and to a test. */}
          <div
            aria-label="trial reward"
            className={cn(
              "font-mono text-[32px] font-semibold leading-none tracking-[-0.02em]",
              voided && "text-faint",
            )}
          >
            {notJudged ? "not graded" : voided || verdict.reward === null ? "—" : verdict.reward.toFixed(2)}
          </div>
          <div className="mt-2.5 h-[3px] w-[150px] overflow-hidden rounded-[3px] bg-elev2">
            <i
              className={cn(
                "block h-full transition-[width] duration-500 ease-out",
                verdict.reward !== null && verdict.reward > 0 ? "bg-accent" : "bg-elev2",
              )}
              style={{ width: `${(verdict.reward ?? 0) * 100}%` }}
            />
          </div>
        </div>

        <div className="min-w-0 flex-1 font-mono text-[11.5px] leading-[1.7] text-muted">
          {voided ? (
            <span className="text-warn">
              void — {data.verifier.exceptionType} raised before a reward file was written.
              <br />
              Not a score. Excluded from metrics (§8.4d).
            </span>
          ) : verdict.hasDetails ? (
            <>
              {verdict.passedCount} of {verdict.criteriaCount} criteria
              <br />
              {verdict.dimensions.length} reward dimension
              {verdict.dimensions.length === 1 ? "" : "s"}
            </>
          ) : verdict.foreignDetails ? (
            <>task-specific reward details — not the platform&rsquo;s dimension shape</>
          ) : (
            <>reward.json only — no per-criterion detail was written</>
          )}
        </div>
      </header>

      {config.showGate ? (
        <section className="border-b border-border-soft px-3.5 py-3">
          <div className="flex items-center gap-2">
            <h3 className="section-label">validity gate</h3>
            <Chip tone={gate.outcome === null ? "neutral" : GATE_OUTCOME_TONE[gate.outcome]}>
              {gate.outcome === null ? "unavailable" : gate.outcome.replace(/_/g, " ")}
            </Chip>
          </div>

          <ol className="mt-2.5">
            {gate.rungs.map((rung) => (
              <Rung key={rung.id} rung={rung} />
            ))}
          </ol>

          <p className="mt-2.5 text-[12px] leading-relaxed text-muted">{gate.reading}</p>

          {/* First-run only: a recorded gate makes rerunning the probes
              pointless, so the button exists exactly while nothing does. */}
          {!gateRan && gate.outcome !== null ? (
            <div className="mt-2.5 flex items-center gap-2">
              <button
                type="button"
                className="button-primary"
                disabled={gateQueued}
                onClick={() => {
                  setGateError(null);
                  setGateQueued(true);
                  actions["task.runGate"]().catch((cause: unknown) => {
                    setGateQueued(false);
                    setGateError(
                      cause instanceof Error
                        ? cause.message
                        : "Gate run failed to queue",
                    );
                  });
                }}
              >
                {gateQueued ? "Gate queued…" : "Run gate (nop → oracle)"}
              </button>
              {gateError ? (
                <span role="alert" className="font-mono text-[11.5px] text-danger">
                  {gateError}
                </span>
              ) : null}
            </div>
          ) : null}

          {gate.gateErrors.length > 0 ? (
            <div className="mt-2 flex flex-wrap gap-1.5">
              {gate.gateErrors.map((error) => (
                <Chip key={error} tone="warn">
                  {error.replace(/_/g, " ")}
                </Chip>
              ))}
            </div>
          ) : null}
        </section>
      ) : null}

      {verdict.hasDisagreement ? (
        <p className="border-b border-border-soft bg-warn-dim px-3.5 py-2.5 text-[12px] leading-relaxed text-warn">
          A dimension&rsquo;s reported score does not equal the weighted mean of its own criteria.
          That is either a different aggregation mode or a grader bug — both worth knowing before
          reading the number.
        </p>
      ) : null}

      {verdict.dimensions.map((dimension) => (
        <Dimension key={dimension.name} dimension={dimension} config={config} />
      ))}

      {reportedDimensions.length > 0 ? (
        <dl aria-label="Reported Harbor reward dimensions" className="divide-y divide-border-soft">
          {reportedDimensions.map(([name, score]) => (
            <div key={name} className="flex justify-between px-3.5 py-2 font-mono text-xs">
              <dt>{name}</dt><dd>{score.toFixed(2)}</dd>
            </div>
          ))}
        </dl>
      ) : null}

      {!verdict.hasDetails && !voided ? (
        <p className="px-3.5 py-8 text-center text-[12.5px] text-faint">
          {verdict.foreignDetails
            ? "task-specific reward details (download reward-details.json)"
            : reportedDimensions.length > 0
              ? "The verifier reported dimension scores without per-criterion explanations."
              : scoreOnly
                ? "No per-criterion details are recorded for this score. Any files the grader wrote are in the run folder."
                : notJudged
                  ? "The verifier did not judge this trial."
                  : "This trial has no score yet."}
        </p>
      ) : null}
    </div>
  );
}

/* ── one gate rung ────────────────────────────────────────────────────── */

const RUNG_TONE = {
  pass: "ok",
  fail: "err",
  void: "warn",
  not_run: "faint",
} as const;

const RUNG_CHAR = { pass: "✓", fail: "✗", void: "!", not_run: "·" } as const;

function Rung({ rung }: { rung: GateRung }) {
  return (
    <li className="flex items-start gap-2.5 py-1.5">
      <Glyph tone={RUNG_TONE[rung.status]} className="mt-px h-4 w-4 rounded-[4px] text-[10px]">
        {RUNG_CHAR[rung.status]}
      </Glyph>
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-baseline gap-x-2">
          <span className="font-mono text-[12px]">{rung.label}</span>
          <span className="font-mono text-[11px] text-faint">
            expected {rung.expected.toFixed(1)}
          </span>
        </div>
        <div className="font-mono text-[10.5px] text-faint">{rung.note}</div>
      </div>
      <span
        className={cn(
          "shrink-0 font-mono text-[12.5px] font-semibold",
          rung.status === "pass" ? "text-ok" : rung.status === "fail" ? "text-err" : "text-faint",
        )}
      >
        {/* `null` prints a dash. A rung that never ran is not a rung that
            scored zero — the server's own docstring names this as the bug a
            client most commonly ships. */}
        {rung.observed === null ? "—" : rung.observed.toFixed(2)}
      </span>
    </li>
  );
}

/* ── one reward dimension ─────────────────────────────────────────────── */

function Dimension({
  dimension,
  config,
}: {
  dimension: DerivedDimension;
  config: VerifierPanelConfig;
}) {
  return (
    <section>
      <header className="flex flex-wrap items-center gap-2 border-b border-border-soft bg-elev px-3.5 py-2">
        <span className="font-mono text-[12px] font-medium">{dimension.name}</span>
        <span
          className={cn(
            "font-mono text-[12px] font-semibold",
            dimension.score >= 1 ? "text-ok" : dimension.score > 0 ? "text-warn" : "text-err",
          )}
        >
          {dimension.score.toFixed(2)}
        </span>
        <div className="flex-1" />
        {dimension.notJudged ? (
          <Chip tone="warn">not judged · no answer</Chip>
        ) : dimension.kind ? (
          <Chip>{dimension.kind} judge</Chip>
        ) : null}
        {dimension.judgeAgent ? (
          <EntityChip kind="agent" value={dimension.judgeAgent} />
        ) : null}
        {config.showWeights && dimension.totalWeight > 0 ? (
          <span className="font-mono text-[10.5px] text-faint">w {dimension.totalWeight}</span>
        ) : null}
        {!dimension.agrees && dimension.recomputedScore !== null ? (
          <Chip tone="warn">criteria give {dimension.recomputedScore.toFixed(2)}</Chip>
        ) : null}
      </header>

      {dimension.criteria.map((criterion) => (
        <Criterion key={criterion.id} criterion={criterion} config={config} />
      ))}

      {dimension.criteria.length === 0 ? (
        <p className="px-3.5 py-4 text-[12px] text-faint">
          {dimension.notJudged
            ? `Not judged: the agent produced no final output, so the verifier scored 0 without running the rubric (verifier note: "${dimension.note}").`
            : dimension.note
              ? `Scored with no criteria breakdown. Verifier note: "${dimension.note}".`
              : "Scored with no criteria breakdown — a programmatic dimension, or a judge that returned only a total."}
        </p>
      ) : null}
    </section>
  );
}

function Criterion({
  criterion,
  config,
}: {
  criterion: DerivedCriterion;
  config: VerifierPanelConfig;
}) {
  const [open, setOpen] = useState(!criterion.passed || !config.collapsePassing);
  const expandable = config.showReasoning && criterion.reasoning !== null;

  return (
    <div className="border-b border-border-soft">
      <button
        type="button"
        aria-expanded={expandable ? open : undefined}
        onClick={expandable ? () => setOpen((v) => !v) : undefined}
        disabled={!expandable}
        className={cn(
          "flex w-full items-start gap-2.5 px-3.5 py-2.5 text-left",
          expandable && "hover:bg-elev",
        )}
      >
        <Glyph
          tone={criterion.passed ? "ok" : "err"}
          className="mt-px h-4 w-4 rounded-[4px] text-[10px]"
        >
          {criterion.passed ? "✓" : "✗"}
        </Glyph>

        <span className="min-w-0 flex-1">
          <span className="block text-[12.5px] leading-snug">{criterion.label}</span>
          <span className="mt-0.5 block font-mono text-[10.5px] text-muted">
            {criterion.name}
            {config.showWeights ? ` · w ${criterion.weight}` : ""}
            {/* The judge's literal answer, kept beside the number. A "no" on
                a criterion scoring 1.0 is a calibration bug, and showing only
                one of the two hides it. */}
            {criterion.raw !== null ? ` · judged "${criterion.raw}"` : ""}
          </span>
        </span>

        <span
          className={cn(
            "shrink-0 font-mono text-[12.5px] font-semibold",
            criterion.passed ? "text-ok" : "text-err",
          )}
        >
          {criterion.score.toFixed(1)}
        </span>
      </button>

      {expandable && open ? (
        <p className="border-l-2 border-border-soft px-3.5 py-2 pl-[46px] text-[12px] leading-relaxed text-muted">
          {criterion.reasoning}
        </p>
      ) : null}
    </div>
  );
}
