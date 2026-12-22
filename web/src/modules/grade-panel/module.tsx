"use client";

import { useEffect, useMemo, useState } from "react";

import type { Criterion, GradeEntry } from "@/contracts";
import { Glyph } from "@/components/ui/chip";
import { criterionForGrade, repeatedKeys } from "@/lib/criterion-key";
import { cn } from "@/lib/utils";

import type { ModuleProps } from "../types";
import type { GradePanelConfig } from "./manifest";

type Props = ModuleProps<
  GradePanelConfig,
  "grade" | "criteria",
  "grade.setGroundTruth"
>;

/** Show reported criteria and capability-gated ground-truth annotations. */
export default function GradePanel({
  instanceId,
  config,
  data,
  actions,
  capabilities,
}: Props) {
  const rows = useMemo(() => {
    const multipleSources = repeatedKeys(data.criteria.criteria, (item) => item.id);
    const multipleGrades = repeatedKeys(data.grade.entries, (entry) => entry.criterionId);
    return data.grade.entries.map((entry) => ({
      entry,
      criterion: criterionForGrade(data.criteria.criteria, entry),
      ambiguous: multipleSources.has(entry.criterionId) || multipleGrades.has(entry.criterionId),
    }));
  }, [data.grade.entries, data.criteria.criteria]);

  const passing = rows.filter(
    (r) => r.entry.status === "scored" && r.entry.score !== null && r.entry.score >= 1,
  ).length;
  const totalWeight = data.grade.entries.reduce((s, e) => s + e.weight, 0);
  const score = useAnimatedScore(data.grade.total, config.animateScore);

  return (
    <div>
      <header className="flex items-center gap-3.5 border-b border-border-soft px-3 py-3.5">
        <div>
          <div className="font-mono text-[30px] font-semibold leading-none tracking-[-0.02em]">
            {score.toFixed(2)}
          </div>
          <div className="mt-2 h-[3px] w-[150px] overflow-hidden rounded-[3px] bg-elev2">
            <i
              className="block h-full bg-accent transition-[width] duration-700 ease-out"
              style={{ width: `${score * 100}%` }}
            />
          </div>
        </div>
        <div className="font-mono text-[11.5px] leading-[1.7] text-faint">
          <span>
            {data.grade.reportedReward === null
              ? "reward not measured"
              : `reward ${data.grade.reportedReward.toFixed(2)}`}
          </span>
          <br />
          <span>
            {data.grade.meanScore === null
              ? "mean score not measured"
              : `mean score ${data.grade.meanScore.toFixed(2)}`}
          </span>
          <br />
          {passing} of {rows.length} criteria
          {config.showWeights ? ` · ${totalWeight} weight` : ""}
          {/* Said once, at the panel, rather than repeated under every row. */}
          {config.showGroundTruth && !capabilities.canReview ? (
            <>
              <br />
              Recording ground-truth annotations requires reviewer access.
            </>
          ) : null}
        </div>
      </header>

      {rows.map(({ entry, criterion, ambiguous }) => (
        <GradeRow
          key={`${entry.dimension}:${entry.criterionId}`}
          instanceId={instanceId}
          entry={entry}
          criterion={criterion}
          config={config}
          ambiguous={ambiguous}
          canReview={capabilities.canReview}
          onGroundTruth={(v) => void actions["grade.setGroundTruth"](entry.criterionId, v)}
        />
      ))}

      {rows.length === 0 ? (
        <p className="px-3 py-6 text-center text-[12.5px] text-faint">
          No per-criterion grades recorded. The aggregate score is shown above.
        </p>
      ) : null}
    </div>
  );
}

function GradeRow({
  instanceId,
  entry,
  criterion,
  config,
  ambiguous,
  canReview,
  onGroundTruth,
}: {
  instanceId: string;
  entry: GradeEntry;
  criterion: Criterion | undefined;
  config: GradePanelConfig;
  ambiguous: boolean;
  canReview: boolean;
  onGroundTruth: (score: number) => void;
}) {
  const pass = entry.status === "scored" && entry.score !== null && entry.score >= 1;
  const [open, setOpen] = useState(!pass || !config.collapsePassing);

  const statement =
    criterion?.statement ??
    entry.criterionName ??
    entry.description ??
    (ambiguous
      ? entry.criterionId
      : `Unknown criterion "${entry.criterionId}" — graded against a different bundle version.`);
  const detailId = `${instanceId}-${entry.dimension}-${entry.criterionId}-detail`;

  return (
    <div className="border-b border-border-soft">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={detailId}
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-2.5 px-3 py-2.5 text-left hover:bg-elev"
      >
        <Glyph tone={pass ? "ok" : "err"} className="h-4 w-4 rounded-[4px] text-[10px]">
          {pass ? "✓" : "✗"}
        </Glyph>
        <span className="min-w-0 flex-1 text-[12.5px]">
          <span className={cn(!criterion && !entry.criterionName && "text-warn")}>
            {statement}
          </span>
          <br />
          <span className="font-mono text-[10.5px] text-faint">
            {entry.criterionId}
            {config.showWeights ? ` · w ${entry.weight}` : ""}
            {criterion ? ` · ${criterion.fn}` : ""}
            {entry.groundTruth !== undefined ? ` · GT ${entry.groundTruth.toFixed(1)}` : ""}
          </span>
        </span>
        <span
          className={cn(
            "font-mono text-[12.5px] font-semibold",
            pass ? "text-ok" : "text-err",
          )}
        >
          {entry.score === null ? "—" : entry.score.toFixed(1)}
        </span>
      </button>

      {open ? (
        <div
          id={detailId}
          className="px-3 pb-3 pl-[38px] text-[12px] leading-relaxed text-muted"
        >
          {entry.failureReason ? (
            <div className="rounded-r-md border-l-2 border-err bg-err-dim px-2.5 py-2 font-mono text-[11.5px] text-text">
              {entry.failureReason}
            </div>
          ) : null}
          {entry.error ? (
            <div className="rounded-r-md border-l-2 border-err bg-err-dim px-2.5 py-2 font-mono text-[11.5px] text-text">
              {entry.error}
            </div>
          ) : null}
          {entry.note ? <p className={cn(entry.failureReason && "mt-2")}>{entry.note}</p> : null}

          {config.showGroundTruth && canReview && !ambiguous ? (
            <div className="mt-2.5 flex items-center gap-2 rounded-[var(--radius)] border border-border bg-elev px-2.5 py-2">
              <span className="font-mono text-[11px] text-faint">ground truth</span>
              <div className="flex-1" />
              {[0, 0.5, 1].map((value) => (
                <button
                  key={value}
                  type="button"
                  onClick={() => onGroundTruth(value)}
                  aria-pressed={entry.groundTruth === value}
                  className={cn(
                    "h-6 rounded-[5px] border px-2 font-mono text-[11px] transition-colors",
                    entry.groundTruth === value
                      ? "border-accent bg-accent-dim text-accent"
                      : "border-border text-muted hover:border-faint hover:text-text",
                  )}
                >
                  {value.toFixed(1)}
                </button>
              ))}
            </div>
          ) : null}

        </div>
      ) : null}
    </div>
  );
}

/**
 * Count-up on the headline score — the one flourish the prototype keeps.
 *
 * When disabled the target is returned directly rather than pushed through
 * state, so the effect never sets state synchronously and a reviewer working
 * a queue sees the real number on first paint.
 */
function useAnimatedScore(target: number, enabled: boolean): number {
  const [value, setValue] = useState(0);

  useEffect(() => {
    if (!enabled) return;
    let current = 0;
    const step = target / 22;
    // A score animation that reads nothing from the server, so it is not a poll (Code rule 10).
    // eslint-disable-next-line no-restricted-syntax
    const id = setInterval(() => {
      current += step;
      if (current >= target) {
        current = target;
        clearInterval(id);
      }
      setValue(current);
    }, 22);
    return () => clearInterval(id);
  }, [target, enabled]);

  return enabled ? value : target;
}
