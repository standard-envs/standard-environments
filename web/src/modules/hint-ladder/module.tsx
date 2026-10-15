"use client";

/**
 * The hint ladder (SPEC §8.4e, D19).
 *
 * Presented as a product artifact rather than a debug view, because §8.4f
 * says it is one: "a lab buying tasks is buying confidence that failures are
 * informative, and diagnostics are the evidence for that claim".
 *
 * What is real on this screen today: the oracle rung, and L0 — an L0 run is
 * by definition the instruction as written, which is exactly what every
 * ordinary trial of the task is. L1–L3 need a hint sweep that has not been
 * run, so they render as `not run` and the classifier withholds a shape.
 * That is the honest state, and it is also the useful one: it shows the
 * mandatory rung satisfied and names precisely what is missing.
 */

import { useMemo } from "react";

import { Chip, Glyph } from "@/components/ui/chip";
import { Provenance } from "@/components/ui/provenance";
import {
  CURVE_ACTION_TONE,
  deriveHintCurve,
  MIN_RUNS_PER_RUNG,
  type DerivedRung,
  type HintRun,
  type RungInput,
} from "@/lib/hint-ladder";
import { deriveVerdict, presentGate } from "@/lib/verifier";
import { displayModelName } from "@/lib/self-hosted";
import { cn } from "@/lib/utils";

import type { ModuleProps } from "../types";
import type { HintLadderConfig } from "./manifest";

type Props = ModuleProps<HintLadderConfig, "taskTrials" | "validityGate", never>;

export default function HintLadder({ config, data }: Props) {
  const curve = useMemo(() => {
    const gate = presentGate(data.validityGate);
    const oracleRung = gate.rungs.find((r) => r.id === "oracle");
    // A gate row has one authoritative oracle aggregate. Never turn it back
    // into a history of synthetic runs.
    const oracle: HintRun[] =
      oracleRung !== undefined && oracleRung.status !== "not_run"
        ? [{ agent: "oracle", model: null, score: oracleRung.observed }]
        : [];

    // …and L0 from its ordinary graded trials, which are unhinted by
    // definition. Hints "are never part of the instruction" (§8.4e), so a
    // normal run IS the L0 rung — not a stand-in for it.
    const l0: HintRun[] = data.taskTrials.trials.map((trial) => ({
      agent: trial.agent,
      model: trial.model,
      score: deriveVerdict(trial.reward, trial.rewardDetails).reward,
    }));

    const input: RungInput = {};
    if (oracle.length > 0) Object.assign(input, { oracle });
    if (l0.length > 0) Object.assign(input, { L0: l0 });

    // The baseline check is the EMPTY environment — the gate's nop rung — not
    // L0. `undefined` when nop never ran, because "unknown" and "no" are
    // different answers and only one of them is safe to render as a blocker.
    const nop = gate.rungs.find((r) => r.id === "nop");
    const baselinePasses = nop?.status === "fail" ? true : nop?.status === "pass" ? false : undefined;

    return deriveHintCurve(input, { baselinePasses });
  }, [data.validityGate, data.taskTrials]);

  const ran = curve.rungs.filter((r) => r.ran);
  const notRun = curve.rungs.filter((r) => !r.ran);

  return (
    <div>
      <Provenance
        state={ran.length === 0 ? "awaiting" : notRun.length > 0 ? "partial" : "measured"}
        measured={
          ran.length > 0
            ? `${ran.map((r) => r.id).join(", ")} from real trials`
            : undefined
        }
        awaiting={
          notRun.length > 0
            ? `a hint sweep for ${notRun.map((r) => r.id).join(", ")} (harbor sweeps --hints-file, n≥${MIN_RUNS_PER_RUNG})`
            : undefined
        }
      />

      <header className="border-b border-border-soft px-3.5 py-3">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="section-label">curve shape</h3>
          <Chip tone={CURVE_ACTION_TONE[curve.action]}>{curve.shape.replace(/_/g, " ")}</Chip>
          <Chip>{curve.action}</Chip>
        </div>
        <p className="mt-2 text-[12.5px] leading-relaxed text-muted">{curve.reading}</p>

        {config.showScalars ? (
          <dl className="mt-2.5 flex flex-wrap gap-x-5 gap-y-1.5 font-mono text-[11.5px]">
            <Scalar
              label="rung at first pass"
              value={curve.rungAtFirstPass ?? "none"}
              hint="A single ordinal difficulty value, fittable to an IRT model before you have a population of agents."
            />
            <Scalar
              label="cross-agent variance @ L2"
              value={curve.l2Variance === null ? "—" : curve.l2Variance.toFixed(3)}
              hint="Discrimination proxy. A task where every agent gets the same result at the standard rung carries no ranking information, however clean its curve."
            />
          </dl>
        ) : null}
      </header>

      <ol>
        {curve.rungs.map((rung) => (
          <Rung key={rung.id} rung={rung} showRuns={config.showRuns} />
        ))}
      </ol>

      {config.showProvenance ? (
        <footer className="space-y-2 border-t border-border-soft px-3.5 py-3 text-[11.5px] leading-relaxed text-faint">
          <p>
            Rungs are stored per task digest and versioned, not recomputed on view. A revised task
            gets fresh diagnostics rather than inheriting stale ones — which is why a fork never
            shows its parent&rsquo;s numbers (§8.4f, §8.4g).
          </p>
          <p>
            The ladder is our own design. It is <strong>not</strong> a Tencent methodology and must
            not be attributed to one; their task validation uses oracle gates, not hints.
          </p>
        </footer>
      ) : null}
    </div>
  );
}

function Scalar({ label, value, hint }: { label: string; value: string; hint: string }) {
  return (
    <div className="flex items-baseline gap-1.5" title={hint}>
      <dt className="text-faint">{label}</dt>
      <dd className="font-medium">{value}</dd>
    </div>
  );
}

/* ── one rung ─────────────────────────────────────────────────────────── */

function Rung({ rung, showRuns }: { rung: DerivedRung; showRuns: boolean }) {
  const notRun = !rung.ran;
  const spread = rung.min !== null && rung.max !== null && rung.max - rung.min > 0.001;

  return (
    <li
      className={cn(
        "border-b border-border-soft px-3.5 py-2.5",
        notRun && "opacity-55",
        rung.id === "oracle" && "bg-elev",
      )}
    >
      <div className="flex items-start gap-2.5">
        <Glyph
          tone={notRun ? "faint" : rung.sufficient ? "accent" : "warn"}
          className="mt-px h-4 w-4 rounded-[4px] text-[10px]"
        >
          {rung.id === "oracle" ? "★" : rung.id.slice(1)}
        </Glyph>

        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
            <span className="text-[12.5px] font-medium">{rung.label}</span>
            <span className="font-mono text-[11px] text-faint">{rung.content}</span>
          </div>
          <div className="mt-0.5 font-mono text-[10.5px] text-faint">{rung.question}</div>

          {showRuns && rung.runs.length > 0 ? (
            <div className="mt-1.5 flex flex-wrap gap-1">
              {rung.runs.map((run, i) => (
                <span
                  key={`${run.agent}-${i}`}
                  className={cn(
                    "rounded-[4px] border px-1.5 py-px font-mono text-[10px]",
                    run.score === null
                      ? "border-warn bg-warn-dim text-warn"
                      : "border-border bg-elev2 text-muted",
                  )}
                  title={displayModelName(run.model) ?? run.agent}
                >
                  {run.agent} {run.score === null ? "void" : run.score.toFixed(2)}
                </span>
              ))}
            </div>
          ) : null}
        </div>

        <div className="w-[124px] shrink-0 text-right">
          <div
            className={cn(
              "font-mono text-[13px] font-semibold",
              rung.mean === null ? "text-faint" : "text-text",
            )}
          >
            {rung.mean === null ? "not run" : rung.mean.toFixed(2)}
          </div>

          {rung.mean !== null ? (
            <>
              <div className="mt-1.5 ml-auto h-[3px] w-full overflow-hidden rounded-[3px] bg-elev2">
                <i
                  className={cn("block h-full", rung.sufficient ? "bg-accent" : "bg-warn")}
                  style={{ width: `${Math.max(rung.mean, 0) * 100}%` }}
                />
              </div>
              <div className="mt-1 font-mono text-[10px] text-faint">
                n={rung.n}
                {rung.voids > 0 ? ` · ${rung.voids} void` : ""}
                {spread ? ` · ${rung.min?.toFixed(2)}–${rung.max?.toFixed(2)}` : ""}
              </div>
              {!rung.sufficient ? (
                <div
                  className="font-mono text-[10px] text-warn"
                  title={`At least ${MIN_RUNS_PER_RUNG} runs per rung are required to distinguish a curve from noise.`}
                >
                  below n≥{MIN_RUNS_PER_RUNG}
                </div>
              ) : null}
            </>
          ) : null}
        </div>
      </div>
    </li>
  );
}
