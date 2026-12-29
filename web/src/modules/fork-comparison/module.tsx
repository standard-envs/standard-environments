"use client";

import { useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { Button } from "@/components/ui/button";
import {
  ComparisonGateRunError,
  type ComparisonMeasurement,
  type CriterionDiff,
  type ForkComparisonSide,
  type TextFieldDiff,
} from "@/contracts";
import { cn } from "@/lib/utils";

import type { ModuleProps } from "../types";

type Props = ModuleProps<
  Record<string, never>,
  "forkComparison",
  "draft.runGate" | "ui.openDraft"
>;

interface GateErrorView {
  readonly message: string;
  readonly remedy?: string;
}

function gateErrorView(cause: unknown): GateErrorView {
  if (cause instanceof ComparisonGateRunError) {
    return { message: cause.message, remedy: cause.remedy };
  }
  if (
    cause instanceof Error &&
    cause.name === "ComparisonGateRunError" &&
    "remedy" in cause &&
    typeof cause.remedy === "string"
  ) {
    return { message: cause.message, remedy: cause.remedy };
  }
  return {
    message: cause instanceof Error ? cause.message : "Gate run failed",
    remedy: "Retry the gate. If it is refused again, reload the comparison.",
  };
}

export default function ForkComparisonModule({
  data,
  actions,
  capabilities,
}: Props) {
  const [confirming, setConfirming] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<GateErrorView>();
  const comparison = data.forkComparison;
  const gate = comparison.gateRun;

  async function runGate() {
    if (!confirming) {
      setConfirming(true);
      return;
    }
    setPending(true);
    setError(undefined);
    try {
      await actions["draft.runGate"]();
      setConfirming(false);
    } catch (cause) {
      setError(gateErrorView(cause));
    } finally {
      setPending(false);
    }
  }

  return (
    <div className="p-4">
      <header className="mb-4 flex flex-wrap items-start gap-3">
        <h1 className="text-lg font-semibold">Parent vs fork comparison</h1>
        <div className="flex-1" />
        <Button
          variant="ghost"
          onClick={() => actions["ui.openDraft"](comparison.draftId)}
        >
          Edit fork
        </Button>
        <div
          role="group"
          aria-label="Fork gate controls"
          className="flex max-w-md flex-wrap items-center justify-end gap-2"
        >
          <span className="font-mono text-xs text-muted">
            preflight ${gate.estimatedUsd.toFixed(2)}
          </span>
          <Button
            onClick={() => void runGate()}
            disabled={!capabilities.canWrite || gate.active || pending}
            variant={confirming ? "danger" : "primary"}
          >
            {gate.active
              ? "Gate running…"
              : pending
                ? "Starting…"
                : confirming
                  ? `Confirm spend $${gate.estimatedUsd.toFixed(2)}`
                  : "Run fork gate"}
          </Button>
          {confirming && !pending ? (
            <Button variant="ghost" onClick={() => setConfirming(false)}>
              Cancel
            </Button>
          ) : null}
          {error ? (
            <div role="alert" className="basis-full text-right text-xs text-err">
              <div><CreditRefusalText text={error.message} /></div>
              {error.remedy ? <div className="text-muted">{error.remedy}</div> : null}
            </div>
          ) : null}
        </div>
      </header>

      <section
        aria-label="Bundle changes"
        className="mb-4 rounded-lg border border-border bg-panel p-3"
      >
        <h2 className="mb-3 text-sm font-semibold">Bundle changes</h2>
        <div className="grid gap-3 lg:grid-cols-2">
          <DiffField title="Instruction">
            <TextDiff
              unchangedText="Instruction unchanged"
              diff={comparison.diff.instruction}
            />
          </DiffField>
          <DiffField title="Criteria">
            {comparison.diff.criteria.changes.length > 0 || !comparison.diff.criteria.documents?.length ? (
              <CriteriaDiff changes={comparison.diff.criteria.changes} />
            ) : null}
            {comparison.diff.criteria.documents?.map(({ path, status, diff }) => (
              <div key={path} className="mt-2">
                <h4 className="mb-1 font-mono text-xs">{path}{status === "changed" ? "" : ` ${status}`}</h4>
                <TextDiff unchangedText="Rubric unchanged" diff={diff} />
              </div>
            ))}
          </DiffField>
          <DiffField title="task.toml">
            {comparison.diff.taskToml.identityChange ? (
              <p className="mb-2 text-xs text-muted">
                Task identity {comparison.diff.taskToml.identityChange.parent} →{" "}
                {comparison.diff.taskToml.identityChange.fork}
              </p>
            ) : null}
            <TextDiff
              unchangedText="Content unchanged"
              diff={comparison.diff.taskToml}
            />
          </DiffField>
          <DiffField title="Apps">
            <AppsDiff
              added={comparison.diff.apps.added}
              removed={comparison.diff.apps.removed}
            />
          </DiffField>
        </div>
      </section>

      <div className="grid gap-3 lg:grid-cols-2">
        <DiagnosticSide kind="Parent" side={comparison.parent} />
        <DiagnosticSide kind="Fork" side={comparison.fork} />
      </div>
    </div>
  );
}

function DiffField({
  title,
  children,
}: {
  title: string;
  children: React.ReactNode;
}) {
  return (
    <section className="rounded border border-border-soft p-3">
      <h3 className="mb-2 text-xs font-semibold text-muted">{title}</h3>
      {children}
    </section>
  );
}

function TextDiff({
  unchangedText,
  diff,
}: {
  unchangedText: string;
  diff: TextFieldDiff;
}) {
  if (diff.status === "unchanged") {
    return <p className="text-xs text-faint">{unchangedText}</p>;
  }
  return (
    <div className="whitespace-pre-wrap break-words font-mono text-xs">
      {diff.lines.map((line, index) => (
        <code
          key={`${line.kind}-${index}-${line.value}`}
          className={cn(
            "block",
            line.kind === "added" && "text-ok",
            line.kind === "removed" && "text-err",
            line.kind === "unchanged" && "text-faint",
          )}
        >
          {line.kind === "added" ? "+ " : line.kind === "removed" ? "− " : "  "}
          {line.value}
        </code>
      ))}
    </div>
  );
}

function CriteriaDiff({ changes }: { changes: readonly CriterionDiff[] }) {
  if (changes.length === 0) return <p className="text-xs text-faint">Criteria unchanged</p>;
  return (
    <ul className="grid gap-2 text-xs">
      {changes.map((change) => (
        <li key={change.id}>
          {change.status === "added" || change.status === "removed" ? (
            <span className={change.status === "added" ? "text-ok" : "text-err"}>
              {change.id} {change.status}
            </span>
          ) : (
            <>
              <strong>{change.id}</strong>
              <ul className="ml-3 mt-1 grid gap-1 text-muted">
                {change.fields.map((field) => (
                  <li key={field.field}>
                    {field.field} {field.parent} → {field.fork}
                  </li>
                ))}
              </ul>
            </>
          )}
        </li>
      ))}
    </ul>
  );
}

function AppsDiff({
  added,
  removed,
}: {
  added: readonly string[];
  removed: readonly string[];
}) {
  if (added.length === 0 && removed.length === 0) {
    return <p className="text-xs text-faint">Apps unchanged</p>;
  }
  return (
    <ul className="font-mono text-xs">
      {added.map((app) => (
        <li key={`added-${app}`} className="text-ok">
          + {app}
        </li>
      ))}
      {removed.map((app) => (
        <li key={`removed-${app}`} className="text-err">
          − {app}
        </li>
      ))}
    </ul>
  );
}

function DiagnosticSide({
  kind,
  side,
}: {
  kind: "Parent" | "Fork";
  side: ForkComparisonSide;
}) {
  const heading = `${kind} ${side.label}`;
  return (
    <section
      aria-label={heading}
      className="min-w-0 rounded-lg border border-border bg-panel p-3"
    >
      <h2 className="text-sm font-semibold">{heading}</h2>
      <div className="truncate font-mono text-xs text-faint" title={side.digest}>
        {side.digest.slice(0, 20)}…
      </div>
      <dl className="mt-3 grid gap-3 sm:grid-cols-2">
        <Instrument label="Gate" value={side.instruments.gate} />
        <Instrument label="Criterion outcomes" value={side.instruments.criterionResults} />
        <Instrument label="Hint curve" value={side.instruments.hintCurve} />
        <Instrument label="Failure attribution" value={side.instruments.failureAttribution} />
      </dl>
    </section>
  );
}

function Instrument({
  label,
  value,
}: {
  label: string;
  value: ComparisonMeasurement;
}) {
  return (
    <div>
      <dt className="text-xs text-muted">{label}</dt>
      <dd className="text-sm">
        {value.status === "measured" ? value.summary : "not measured"}
      </dd>
    </div>
  );
}
