"use client";

/** Recorded scores and criterion evidence, with task validity shown separately. */

import { useState } from "react";

import { Markdown } from "@/components/ui/markdown";
import { Chip, Glyph } from "@/components/ui/chip";
import { EntityChip } from "@/components/ui/entity-chip";
import {
  deriveVerdict,
  GATE_OUTCOME_TONE,
  presentGate,
  type DerivedCriterion,
  type DerivedDimension,
  type GateRung,
} from "@/lib/verifier";
import { integrityLabel, ranksByPreference } from "@/lib/human-preference";
import { cn } from "@/lib/utils";

import { hasWiredAction, type ModuleProps } from "../types";
import type { VerifierPanelConfig } from "./manifest";

type Props = ModuleProps<VerifierPanelConfig, "verifier" | "validityGate", "task.runGate">;

const GRADING_LABELS: Record<string, string> = {
  automated: "Automated checks",
  llm_judge: "LLM judge",
  hybrid: "Automated checks + LLM judge",
};

/** The score chip's label: the first state that holds, in precedence order. */
function scoreStatusLabel(state: {
  voided: boolean;
  countedZero: boolean;
  notJudged: boolean;
  integrity: boolean;
  refused: boolean;
  graded: boolean;
}): string {
  if (state.voided) return "No score";
  if (state.countedZero) return "Scored 0 · no answer";
  if (state.notJudged) return "Not graded";
  if (state.integrity) return "Execution integrity";
  if (state.refused) return "Scored 0 · refusal";
  if (state.graded) return "Scored";
  return "No score recorded";
}

/** Present recorded scores separately from criterion detail and task validity. */
export default function VerifierPanel({ config, data, actions }: Props) {
  const [gateQueued, setGateQueued] = useState(false);
  const [gateError, setGateError] = useState<string | null>(null);
  const verdict = deriveVerdict(
    data.verifier.reward,
    data.verifier.rewardDetails,
    data.verifier.scoreReason ?? null,
  );
  // A failure read from a step or split-agent record voids a trial that names no exception.
  const voided = data.verifier.reward === null &&
    (data.verifier.exceptionType !== null || !!data.verifier.attemptFailure);
  const notJudged = !voided && data.verifier.exceptionType === null &&
    (verdict.reward === null || verdict.reward === 0) &&
    (verdict.dimensions.length > 0
      ? verdict.dimensions.every((dimension) => dimension.notJudged)
      : data.verifier.scoreReason === "no_answer");
  // A no-answer after agent output is the agent's failure, shown as a scored 0.
  const countedZero = notJudged && data.verifier.noAnswerCounts === true;
  const gate = presentGate(data.validityGate);

  const gateRan = gate.outcome !== null && gate.outcome !== "not_run";
  // A task's own reward-details.json is graded evidence too (Codex P2, PR 415 r4).
  const detailedNames = new Set(verdict.dimensions.map((dimension) => dimension.name));
  const reportedDimensions = Object.entries(data.verifier.reward ?? {}).filter(
    ([name]) => name !== "reward" && !detailedNames.has(name),
  );
  const graded = !voided && !notJudged && (verdict.reward !== null || verdict.hasDetails || verdict.foreignDetails || reportedDimensions.length > 0);
  // The grader only checks the run worked; people rank the outputs (`se.toml` result role).
  // Review note: an integrity grade with dimensions but no scalar reward stays "Scored";
  // none of production's 24 integrity trials has one (2026-11-03), and their graders
  // always write `reward`, so the label waits for a real case.
  const integrity = graded && verdict.reward !== null && ranksByPreference(data.verifier.machineResultRole);
  // A refused attempt's 0; the label names the reason unless the launch ranks by integrity.
  const refused = graded && data.verifier.scoreReason === "refusal";

  return (
    <div>
      <div className="flex flex-wrap items-center gap-2 border-b border-border-soft bg-elev px-3.5 py-2 text-xs text-muted">
        <Chip tone={graded ? "ok" : "neutral"}>
          {scoreStatusLabel({ voided, countedZero, notJudged, integrity, refused, graded })}
        </Chip>
        {data.verifier.regrade ? (
          <Chip
            tone="accent"
            title={`Scores from regrade job ${data.verifier.regrade.jobId ?? "unknown"}, trial ${data.verifier.trialId}; the original attempt's grading is on that trial's history.`}
          >
            regraded
          </Chip>
        ) : null}
        {data.verifier.gradingType ? (
          <span title="Grading method declared in the task's metadata; not a record of which checks ran.">
            {GRADING_LABELS[data.verifier.gradingType] ?? data.verifier.gradingType.replaceAll("_", " ")}
          </span>
        ) : null}
        {verdict.hasDetails ? (
          <span>{verdict.criteriaCount} criterion results recorded</span>
        ) : verdict.foreignDetails ? (
          <span>reward-details.json · task-specific report</span>
        ) : reportedDimensions.length > 0 && !notJudged ? (
          <span>Reported dimension scores</span>
        ) : null}
      </div>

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
            {countedZero ? "0.00" : notJudged ? "not graded" : voided || verdict.reward === null ? "—" : integrity ? integrityLabel(verdict.reward) : verdict.reward.toFixed(2)}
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
              void — {data.verifier.exceptionType ?? data.verifier.attemptFailure?.code}
              <br />
              {data.verifier.failureReason ? (
                <span className="block whitespace-pre-wrap break-words">
                  {data.verifier.failureReason}
                </span>
              ) : null}
              Not a score. Excluded from metrics.
            </span>
          ) : countedZero ? (
            <>The agent worked but wrote no final answer, so it scores 0.</>
          ) : notJudged ? (
            <>No agent output was available to judge.</>
          ) : integrity ? (
            data.verifier.reviewEnabled === true
              ? <>Execution integrity, not a quality score. People rank this output under Human preference.</>
              : <>Execution integrity, not a quality score. No review round shows this output.</>
          ) : verdict.hasDetails ? (
            <>
              {verdict.passedCount} of {verdict.criteriaCount} criteria
              <br />
              {verdict.dimensions.length} reward dimension
              {verdict.dimensions.length === 1 ? "" : "s"}
            </>
          ) : verdict.foreignDetails ? (
            <>Task-specific grading report</>
          ) : graded ? (
            <>{verdict.reward !== null ? "Overall score" : "Dimension scores"}</>
          ) : (
            <>No grading result has been recorded.</>
          )}
        </div>
      </header>

      {data.verifier.detailsError ? (
        <p role="alert" className="border-b border-border-soft px-3.5 py-3 text-xs text-warn">{data.verifier.detailsError}</p>
      ) : null}
      {data.verifier.evidenceInvalid ? (
        <p className="border-b border-border-soft px-3.5 py-3 text-xs text-warn">
          Retained grader report. This trial’s evidence validation failed; displaying the report does not change that status.
        </p>
      ) : null}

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

          {/* First-run only: hide when a gate already ran or the host wired no runGate action. */}
          {!gateRan && gate.outcome !== null && hasWiredAction(actions["task.runGate"]) ? (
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
                <span role="alert" className="font-mono text-[11.5px] text-err">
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

      {!verdict.hasDetails && graded && !data.verifier.detailsError ? (
        <p className="px-3.5 py-4 text-[12.5px] leading-relaxed text-muted">
          {verdict.foreignDetails
            ? "task-specific reward details (download reward-details.json)"
            : reportedDimensions.length > 0
              ? "The verifier reported dimension scores without per-criterion explanations."
            : <>The verifier reported an overall score without separate criterion results. <span>Any files the grader wrote are in the run folder.</span></>}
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
        <div className="border-l-2 border-border-soft px-3.5 py-2 pl-[46px] text-[12px] leading-relaxed text-muted">
          <Markdown images={false}>{criterion.reasoning ?? ""}</Markdown>
        </div>
      ) : null}
    </div>
  );
}
