"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { pluginSettingsHref } from "@/app/(app)/settings/settings-sections";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { Button, buttonVariants } from "@/components/ui/button";
import { Chip, type ChipProps } from "@/components/ui/chip";
import {
  useHarborChecks,
  type HarborChecksCard,
  type HarborChecksLine,
  type HarborChecksSubject,
} from "@/data/harbor-checks";
import { trapTab, useRestoreFocus } from "@/lib/modal-focus";
import { displayModelName } from "@/lib/self-hosted";

type Run = NonNullable<HarborChecksCard["run"]>;
type Criterion = { readonly name: string; readonly outcome: string; readonly explanation: string | null };

/** The Harbor checks button and its report card, for a task version or a draft revision. */
export function HarborChecks({ devUserId, subject }: { devUserId: string; subject: HarborChecksSubject }) {
  const { card, run } = useHarborChecks(devUserId, subject);
  const [open, setOpen] = useState(false);
  const data = card.data;
  const running = data?.state === "running" || run.isPending;
  const failed = data?.run?.lines.filter((line) => line.passed === false).length ?? 0;
  let title: string;
  if (!data) title = "Loading Harbor checks";
  else if (data.state === "passed") title = "Every line passed for this version";
  else if (running) title = "Harbor checks are running";
  else if (!data.canRun) title = "Only the author or an admin may run Harbor checks";
  else if (!data.hasPick) title = data.refusal ?? "Pick the CLI, model and key Harbor checks run on in Settings, Plugins first";
  else title = `Runs no-op, oracle, analyze, check and lint in order (about $${data.estimatedUsd.toFixed(2)})`;

  const summary = summaryChip(data?.state, running, failed);
  return (
    <div className="relative flex items-center gap-1.5" data-harbor-checks={data?.state ?? "loading"}>
      <Button
        variant="primary"
        size="sm"
        disabled={!data || !data.canRun || !data.hasPick || running}
        title={title}
        onClick={() => run.mutate(subject)}
      >
        {running ? "Harbor checks running…" : "Harbor checks"}
      </Button>
      {data?.canRun && !data.hasPick ? (
        <Link href={pluginSettingsHref("harbor-checks")} className={buttonVariants({ size: "sm" })}>
          Harbor checks settings
        </Link>
      ) : null}
      {data?.run ? (
        <Button size="sm" aria-expanded={open} onClick={() => setOpen((value) => !value)}>
          Report card
          <Chip tone={summary.tone}>{summary.label}</Chip>
        </Button>
      ) : null}
      {run.error ? (
        <span role="alert" className="text-[11.5px] text-err">
          <CreditRefusalText text={run.error.message} />
        </span>
      ) : card.error ? (
        <span role="alert" className="text-[11.5px] text-err">
          Harbor checks unavailable: {card.error.message}
        </span>
      ) : null}
      {/* On document.body: the header's backdrop blur makes it the containing block of a fixed child, which clips the card. */}
      {open && data?.run ? createPortal(<ReportCard run={data.run} onClose={() => setOpen(false)} />, document.body) : null}
    </div>
  );
}

/** The numbered lines, each with its result and what it read, as a fixed overlay. */
function ReportCard({ run, onClose }: { run: Run; onClose: () => void }) {
  const cardRef = useRef<HTMLElement>(null);
  // Declared before the focus effect, so it records the opener, not the card.
  useRestoreFocus();
  useEffect(() => {
    cardRef.current?.focus();
  }, []);
  useEffect(() => {
    const close = (event: KeyboardEvent) => event.key === "Escape" && onClose();
    window.addEventListener("keydown", close);
    return () => window.removeEventListener("keydown", close);
  }, [onClose]);
  return (
    <div className="fixed inset-0 z-50 flex items-start justify-center bg-black/40 p-6" onClick={onClose}>
      <section
        ref={cardRef}
        role="dialog"
        aria-modal="true"
        aria-label="Harbor checks report card"
        tabIndex={-1}
        className="max-h-[80vh] w-[min(680px,calc(100vw-32px))] overflow-auto rounded border border-border bg-panel p-3 text-[12px] text-text shadow-xl outline-none"
        onClick={(event) => event.stopPropagation()}
        onKeyDown={(event) => trapTab(event, cardRef.current)}
      >
        <header className="mb-2 flex items-center justify-between gap-3">
          <strong>Harbor checks report card</strong>
          <Button size="sm" onClick={onClose}>
            Close
          </Button>
        </header>
        <p className="mb-2 text-muted">
          {run.agent} · {displayModelName(run.model) ?? run.model} · Harbor {run.harborVersion}
        </p>
        <JudgeLine run={run} />
        <ol className="space-y-2">
          {run.lines.map((line) => (
            <li key={line.step} className="rounded border border-border p-2" data-line={line.step}>
              <div className="flex items-center justify-between gap-3">
                <span>
                  {line.number}. {line.label}: <span className="font-mono">{line.result}</span>
                </span>
                <LineMark passed={line.passed} />
              </div>
              <LineDetails line={line} run={run} />
            </li>
          ))}
        </ol>
      </section>
    </div>
  );
}

/** The AI judge the task's grader ran with, or why it ran with none; nothing for a run
 *  pressed before the card recorded whether its task needed one. */
function JudgeLine({ run }: { run: Run }) {
  if (run.judgeNeeded === null) return null;
  let text: string;
  if (run.judge) text = `AI judge: ${run.judge}`;
  else if (run.judgeNeeded) text = "AI judge: none, so the grader's judged findings did not score";
  else text = "No AI judge in this task";
  return (
    <p className="mb-2 font-mono text-[11px] text-faint" data-judge={run.judge ?? (run.judgeNeeded ? "missing" : "none")}>
      {text}
    </p>
  );
}

/** A line's verdict as a status chip; null means its step has not run yet. */
function LineMark({ passed }: { passed: boolean | null }) {
  if (passed === null) return <Chip>pending</Chip>;
  return passed ? <Chip tone="ok">pass</Chip> : <Chip tone="err">fail</Chip>;
}

/** An analyzed trial by the line of the agent it ran ("No-op trial"), else its folder name. */
function trialLabel(row: Record<string, unknown>, lines: readonly HarborChecksLine[]): string {
  const ran = lines.find((line) => line.step === row.agent);
  return ran ? `${ran.label} trial` : String(row.trial_name ?? "trial");
}

/** What one line read: the trial, each analyzed trial, each criterion, or each lint finding. */
function LineDetails({ line, run }: { line: HarborChecksLine; run: Run }) {
  const step = stepReport(run.report, line.step);
  if (line.step === "nop" || line.step === "oracle") {
    const trialId = line.step === "nop" ? run.nopTrialId : run.oracleTrialId;
    return trialId ? (
      <Link href={`/trials/${trialId}`} className={buttonVariants({ size: "sm" }) + " mt-1.5"}>
        Open the {line.label.toLowerCase()} trial
      </Link>
    ) : null;
  }
  if (!step) return null;
  if (step.status !== "ran") {
    return typeof step.error === "string" ? <p className="mt-1 text-err">{step.error}</p> : null;
  }
  if (line.step === "analyze") {
    const results = Array.isArray(step.results) ? step.results : [];
    return (
      <div className="mt-1.5 space-y-1.5">
        {results.map((result, index) => {
          const row = record(result);
          return (
            <div key={String(row.trial_name ?? index)}>
              <p className="font-mono text-muted">{trialLabel(row, run.lines)}</p>
              {typeof row.error === "string" ? <p className="text-err">{row.error}</p> : null}
              {typeof row.summary === "string" ? <p className="whitespace-pre-wrap">{row.summary}</p> : null}
              <Criteria items={criteria(row.checks)} />
            </div>
          );
        })}
      </div>
    );
  }
  if (line.step === "check") {
    return (
      <div className="mt-1.5">
        {typeof step.result_error === "string" ? <p className="text-err">{step.result_error}</p> : null}
        <Criteria items={criteria(step.checks)} />
      </div>
    );
  }
  const findings = Array.isArray(step.findings) ? step.findings.map(record) : [];
  return findings.length > 0 ? (
    <ul className="mt-1.5 space-y-0.5 font-mono text-[11px]">
      {findings.map((finding, index) => (
        <li key={index}>
          {String(finding.path ?? "")}
          {typeof finding.line === "number" ? `:${finding.line}` : ""} [{String(finding.rule ?? "")}]{" "}
          {String(finding.message ?? "")}
        </li>
      ))}
    </ul>
  ) : null;
}

/** Each criterion's outcome and the judge's explanation. */
function Criteria({ items }: { items: readonly Criterion[] }) {
  if (items.length === 0) return null;
  return (
    <ul className="mt-1 space-y-1">
      {items.map((item) => (
        <li key={item.name}>
          <span className="flex items-center gap-2">
            <span className="font-mono">{item.name}</span>
            <Chip tone={outcomeTone(item.outcome)}>
              {item.outcome.replace("_", " ")}
            </Chip>
          </span>
          {item.explanation ? <p className="whitespace-pre-wrap text-muted">{item.explanation}</p> : null}
        </li>
      ))}
    </ul>
  );
}

/** A report entry as an object, or empty when it is not one. */
function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}

/** One step's entry in the tail's report, or null when the report has none. */
function stepReport(report: Record<string, unknown> | null, step: string): Record<string, unknown> | null {
  const steps = record(record(report).steps);
  return step in steps ? record(steps[step]) : null;
}

/** A checks map as rows; Harbor requires every outcome, so the fallback only guards a bad payload. */
function criteria(checks: unknown): Criterion[] {
  return Object.entries(record(checks)).map(([name, value]) => {
    const check = record(value);
    return {
      name,
      outcome: typeof check.outcome === "string" ? check.outcome : "fail",
      explanation: typeof check.explanation === "string" ? check.explanation : null,
    };
  });
}

/** The Report card chip: a passed run, then a running one, then its failed-line count. */
function summaryChip(
  state: string | undefined,
  running: boolean,
  failed: number,
): { tone: ChipProps["tone"]; label: string } {
  if (state === "passed") return { tone: "ok", label: "all passed" };
  if (running) return { tone: "neutral", label: "running" };
  return { tone: failed > 0 ? "err" : "neutral", label: `${failed} failed` };
}

/** A criterion outcome's chip tone; `not_applicable` stays neutral. */
function outcomeTone(outcome: string): ChipProps["tone"] {
  if (outcome === "fail") return "err";
  if (outcome === "pass") return "ok";
  return "neutral";
}
