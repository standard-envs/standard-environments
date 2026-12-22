"use client";

import { useMemo, useState } from "react";

import type { Criterion, JsonValue } from "@/contracts";
import { Markdown } from "@/components/ui/markdown";
import { Chip, Glyph } from "@/components/ui/chip";
import { aggregationLabel, criterionRowKey, criterionShowsWeight, repeatedKeys } from "@/lib/criterion-key";
import { cn } from "@/lib/utils";

import type { ModuleProps } from "../types";
import type { CriteriaListConfig } from "./manifest";

type Props = ModuleProps<
  CriteriaListConfig,
  "criteria",
  | "criteria.setWeight"
  | "criteria.setStatement"
  | "criteria.remove"
  | "ui.openCriterion"
>;

/** Present declared structured criteria without inferring task validity from their absence. */
export default function CriteriaList({
  instanceId,
  config,
  data,
  actions,
  capabilities,
}: Props) {
  const rowKey = useMemo(() => criterionRowKey(data.criteria.criteria), [data.criteria.criteria]);
  const ambiguous = useMemo(
    () => repeatedKeys(data.criteria.criteria, (item) => item.id),
    [data.criteria.criteria],
  );
  const visible = useMemo(
    () => data.criteria.criteria.filter((c) => config.kinds.includes(c.kind)),
    [data.criteria.criteria, config.kinds],
  );

  /**
   * Rewardkit's directory convention *is* the grouping: each subdirectory of
   * `tests/` is a named reward dimension aggregated by its own `reward.toml`.
   * So the tree is read off the paths rather than off a separate config.
   */
  const groups = useMemo(() => {
    if (!config.groupByDimension) return [{ dimension: "", items: visible }];
    const byDimension = new Map<string, Criterion[]>();
    for (const c of visible) {
      const list = byDimension.get(c.dimension) ?? [];
      list.push(c);
      byDimension.set(c.dimension, list);
    }
    return [...byDimension.entries()]
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([dimension, items]) => ({ dimension, items }));
  }, [visible, config.groupByDimension]);

  const showWeights = config.showWeights && data.criteria.aggregation !== "reported";
  const totalWeight = visible.reduce((sum, c) => sum + c.weight, 0);

  return (
    <section className="border-b border-border-soft">
      <header className="flex items-center gap-2 px-3 py-2.5">
        <span className="section-label">Criteria</span>
        <div className="flex-1" />
        <span className="font-mono text-[11px] text-faint">
          {(data.criteria.rubricDocuments?.length ?? 0) > 0 && visible.length === 0 ? "Source rubric" : visible.length} · {aggregationLabel(data.criteria.aggregation)}
          {showWeights && visible.length > 0 ? ` · ${totalWeight} weight` : ""}
        </span>
      </header>

      <div className="space-y-3 px-3 pb-3.5">
        {groups.map(({ dimension, items }) => (
          <div key={dimension || "__root"}>
            {config.groupByDimension ? (
              <div className="mb-1.5 flex items-center gap-2">
                <span className="font-mono text-[10.5px] text-faint">
                  {dimension ? `tests/${dimension}/` : "tests/"}
                </span>
                <span className="h-px flex-1 bg-border-soft" />
                {showWeights ? <span className="font-mono text-[10.5px] text-faint">
                  {items.reduce((s, c) => s + c.weight, 0)}w
                </span> : null}
              </div>
            ) : null}

            {items.map((criterion) => (
              <CriterionRow
                key={rowKey(criterion)}
                bodyId={`${instanceId}-${encodeURI(rowKey(criterion))}-body`}
                criterion={criterion}
                config={{
                  ...config,
                  showPaths: config.showPaths || ambiguous.has(criterion.id),
                  showWeights: config.showWeights && criterionShowsWeight(criterion, data.criteria.aggregation),
                }}
                canWrite={capabilities.canWrite && criterion.editable !== false && !ambiguous.has(criterion.id)}
                onWeight={(w) => actions["criteria.setWeight"](criterion.id, w)}
                onStatement={(statement) =>
                  actions["criteria.setStatement"](criterion.id, statement)
                }
                onRemove={() => actions["criteria.remove"](criterion.id)}
                onOpen={ambiguous.has(criterion.id) ? undefined : () => actions["ui.openCriterion"](criterion.id)}
              />
            ))}
          </div>
        ))}

        {data.criteria.rubricDocuments?.map((document) => (
          <details key={document.path} className="rounded border border-border p-3" open={visible.length === 0}>
            <summary className="cursor-pointer text-xs text-muted">Rubric · {document.path}</summary>
            {document.path.endsWith(".md") ? (
              <Markdown images={false}>{document.content}</Markdown>
            ) : (
              <pre className="mt-2 max-h-[32rem] overflow-auto whitespace-pre-wrap text-xs">{document.content}</pre>
            )}
          </details>
        ))}

        {visible.length === 0 && !data.criteria.rubricDocuments?.length ? (
          <p className="py-4 text-center text-[12.5px] text-faint">
            {data.criteria.criteria.length > 0
              ? "No criteria match this view."
              : "No structured criteria are recorded. This task may use its own verifier or judge rubric."}
          </p>
        ) : null}
      </div>
    </section>
  );
}

interface RowProps {
  bodyId: string;
  criterion: Criterion;
  config: CriteriaListConfig;
  canWrite: boolean;
  onWeight: (weight: number) => Promise<void>;
  onStatement: (statement: string) => Promise<void>;
  onRemove: () => Promise<void>;
  onOpen?: () => void;
}

function CriterionRow({
  bodyId,
  criterion,
  config,
  canWrite,
  onWeight,
  onStatement,
  onRemove,
  onOpen,
}: RowProps) {
  const [open, setOpen] = useState(config.defaultExpanded);
  const [statement, setStatement] = useState(criterion.statement);
  const [seenStatement, setSeenStatement] = useState(criterion.statement);
  const [weight, setWeight] = useState(String(criterion.weight));
  const [seenWeight, setSeenWeight] = useState(criterion.weight);
  const [saveError, setSaveError] = useState<string>();
  const isJudge = criterion.kind === "judge";

  if (criterion.statement !== seenStatement) {
    setSeenStatement(criterion.statement);
    setStatement(criterion.statement);
  }
  if (criterion.weight !== seenWeight) {
    setSeenWeight(criterion.weight);
    setWeight(String(criterion.weight));
  }

  const commitStatement = async (value: string) => {
    try {
      await onStatement(value);
      setSaveError(undefined);
    } catch (error) {
      setStatement((current) =>
        current === value ? criterion.statement : current,
      );
      setSaveError(authoringErrorMessage(error));
    }
  };

  const commitWeight = async (value: number) => {
    try {
      await onWeight(value);
      setSaveError(undefined);
    } catch (error) {
      setWeight((current) =>
        Number(current) === value ? String(criterion.weight) : current,
      );
      setSaveError(authoringErrorMessage(error));
    }
  };

  const remove = async () => {
    try {
      await onRemove();
      setSaveError(undefined);
    } catch (error) {
      setSaveError(authoringErrorMessage(error));
    }
  };

  return (
    <div className="mb-[7px] overflow-hidden rounded-[var(--radius)] border border-border bg-panel">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={bodyId}
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-start gap-2.5 px-[11px] py-2.5 text-left hover:bg-elev"
      >
        <Glyph tone={isJudge ? "warn" : "accent"} className="mt-px">
          {isJudge ? "AI" : "</>"}
        </Glyph>
        <span className="min-w-0 flex-1">
          <span className="block text-[13px] leading-[1.45]">{criterion.statement}</span>
          <span className="mt-1 flex flex-wrap gap-2.5 font-mono text-[10.5px] text-faint">
            <span>{criterion.id}</span>
            {config.showWeights ? <span>w {criterion.weight}</span> : null}
            <span>{criterion.fn}</span>
            {criterion.shared ? <span>shared</span> : null}
          </span>
          {config.showPaths ? (
            <span className="mt-1 block truncate font-mono text-[10.5px] text-faint">
              {criterion.path}
            </span>
          ) : null}
        </span>
      </button>

      {open ? (
        <div
          id={bodyId}
          className="border-t border-border-soft px-[11px] pb-3 pl-[37px] pt-2.5"
        >
          {canWrite ? (
            <label className="mb-2.5 block">
              <span className="sr-only">criterion statement {criterion.id}</span>
              <textarea
                value={statement}
                rows={2}
                onChange={(event) => setStatement(event.target.value)}
                onBlur={() => {
                  if (statement !== criterion.statement) {
                    void commitStatement(statement);
                  }
                }}
                className={cn(
                  "w-full resize-y rounded-[5px] border border-border bg-panel px-2 py-1.5",
                  "text-[12px] leading-relaxed text-text focus:border-accent focus:outline-none",
                )}
              />
            </label>
          ) : null}
          <dl className="grid grid-cols-[88px_1fr] gap-x-3 gap-y-1.5 text-[12px]">
            <Kv label="kind">{isJudge ? "llm_judge" : "programmatic"}</Kv>
            <Kv label="reward fn">{criterion.fn}</Kv>
            <Kv label="source">{criterion.path}</Kv>
            <Kv label="dimension">{criterion.dimension || "(root)"}</Kv>
            {Object.entries(criterion.config).map(([k, v]) => (
              <Kv key={k} label={k}>
                {formatJsonValue(v)}
              </Kv>
            ))}
          </dl>

          {criterion.rubric ? (
            <div className="mt-2.5 rounded-[var(--radius)] border border-border bg-elev px-2.5 py-2">
              <div className="mb-1 flex items-center gap-2">
                <Chip tone="warn">{criterion.rubric.type}</Chip>
                <span className="font-mono text-[10.5px] text-faint">
                  judge = {criterion.rubric.judge}
                </span>
                {criterion.rubric.negated ? <Chip tone="err">negated</Chip> : null}
              </div>
              <p className="font-mono text-[11.5px] leading-relaxed text-muted">
                {criterion.rubric.prompt}
              </p>
            </div>
          ) : null}

          <div className="mt-2.5 flex items-center gap-2">
            {config.showWeights ? (
              <label className="flex items-center gap-1.5 font-mono text-[11px] text-faint">
                weight
                <input
                  type="number"
                  min={0}
                  step={1}
                  value={weight}
                  disabled={!canWrite}
                  onChange={(event) => setWeight(event.target.value)}
                  onBlur={() => {
                    const parsed = Number(weight);
                    if (weight !== "" && Number.isFinite(parsed) && parsed >= 0) {
                      if (parsed !== criterion.weight) void commitWeight(parsed);
                    } else {
                      setWeight(String(criterion.weight));
                    }
                  }}
                  className={cn(
                    "h-6 w-14 rounded-[5px] border border-border bg-panel px-1.5 text-right font-mono text-[11.5px] text-text",
                    "focus:border-accent focus:outline-none disabled:opacity-50",
                  )}
                />
              </label>
            ) : null}
            <div className="flex-1" />
            {onOpen ? (
              <button
                type="button"
                onClick={onOpen}
                className="rounded-[5px] px-2 py-1 font-mono text-[11px] text-muted hover:bg-elev2 hover:text-text"
              >
                open ↗
              </button>
            ) : null}
            {canWrite ? (
              <button
                type="button"
                onClick={() => void remove()}
                className="rounded-[5px] px-2 py-1 font-mono text-[11px] text-faint hover:bg-err-dim hover:text-err"
              >
                remove
              </button>
            ) : null}
          </div>
          {saveError ? (
            <p role="alert" className="mt-2 text-[11px] text-err">
              {saveError}
            </p>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

function formatJsonValue(value: JsonValue): string {
  if (typeof value === "string") return value;
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

function authoringErrorMessage(error: unknown): string {
  return error instanceof Error ? error.message : "Criterion change was not saved.";
}

function Kv({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <>
      <dt className="font-mono text-[11px] text-faint">{label}</dt>
      <dd className="break-all font-mono text-[11.5px]">{children}</dd>
    </>
  );
}
