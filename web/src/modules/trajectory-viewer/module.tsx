"use client";

import { retainedCostLabel, retainedTokenLabel } from "@/lib/retained-metrics";

/**
 * The trajectory viewer (SPEC §8.4i, D21).
 *
 * Everything interpretive lives in `lib/atif`; this file renders its output.
 * The reason is testability — "where did the run loop" is a claim about data,
 * and a claim about data proved by inspecting rendered markup is barely
 * proved at all.
 *
 * The design brief was that the shape of a run should be legible at a glance.
 * That is the strip under the header: one cell per step, tall where the agent
 * did a lot, coloured where something went wrong. A 120-tool-call run is
 * unreadable as a list and obvious as a profile.
 */

import { useMemo, useState } from "react";

import { Chip, Glyph } from "@/components/ui/chip";
import { EntityChip } from "@/components/ui/entity-chip";
import { ThinkingRow } from "@/components/ui/thinking-row";
import type { AtifSource } from "@/contracts";
import {
  deriveRun,
  filterSteps,
  type DerivedRun,
  type DerivedStep,
  type DerivedToolCall,
} from "@/lib/atif";
import { cn, formatDuration, formatUsd } from "@/lib/utils";

import type { ModuleProps } from "../types";
import type { TrajectoryViewerConfig } from "./manifest";

type Props = ModuleProps<TrajectoryViewerConfig, "trajectory", never>;

const SOURCES: readonly AtifSource[] = ["agent", "user", "system"];

const SOURCE_GLYPH: Record<AtifSource, { char: string; tone: "accent" | "faint" | "neutral" }> = {
  agent: { char: "▸", tone: "accent" },
  user: { char: "◆", tone: "neutral" },
  system: { char: "◇", tone: "faint" },
};

export default function TrajectoryViewer({ instanceId, config, data }: Props) {
  const run = useMemo(() => deriveRun(data.trajectory), [data.trajectory]);

  // Only offer a source the trajectory actually contains — claude-code emits
  // no `system` steps at all, and a dead toggle is worse than no toggle.
  const present = useMemo(
    () => SOURCES.filter((s) => run.steps.some((step) => step.source === s)),
    [run],
  );

  /**
   * The enabled sources, always an EXPLICIT list.
   *
   * It used to start empty and lean on `filterSteps` treating empty as "all".
   * That inverted the control: with `showScene` on, every chip rendered
   * pressed, and clicking the lit `agent` chip set `["agent"]` — hiding
   * `user` and `system` instead of hiding agent. The chip's meaning flipped
   * between clicks. Seeding with the real default means pressed always means
   * shown and a click always removes what you clicked.
   */
  const [sources, setSources] = useState<readonly AtifSource[]>(() =>
    config.showScene ? present : present.filter((s) => s === "agent"),
  );
  const [tool, setTool] = useState<string | null>(null);
  const [onlyFailures, setOnlyFailures] = useState(false);
  const [onlyRepeats, setOnlyRepeats] = useState(false);
  const [query, setQuery] = useState("");

  const visible = useMemo(
    // Every source switched off means nothing is shown. `filterSteps` reads an
    // empty list as "no source constraint", which is the right contract for a
    // filter object but the wrong answer for a user who unticked everything.
    () =>
      sources.length === 0
        ? []
        : filterSteps(run.steps, { sources, tool, onlyFailures, onlyRepeats, query }),
    [run.steps, sources, tool, onlyFailures, onlyRepeats, query],
  );

  const toggleSource = (source: AtifSource) =>
    setSources((current) =>
      current.includes(source) ? current.filter((s) => s !== source) : [...current, source],
    );

  const focusStep = (stepId: number) => {
    document
      .getElementById(`${instanceId}-step-${stepId}`)
      ?.scrollIntoView({ block: "center", behavior: "smooth" });
  };

  return (
    <div className="flex min-h-0 flex-col">
      <RunHeader run={run} showCost={config.showCost} />

      {config.showMinimap ? <Minimap run={run} onSelect={focusStep} /> : null}

      <FilterBar
        run={run}
        present={present}
        sources={sources}
        onToggleSource={toggleSource}
        tool={tool}
        onTool={setTool}
        onlyFailures={onlyFailures}
        onOnlyFailures={setOnlyFailures}
        onlyRepeats={onlyRepeats}
        onOnlyRepeats={setOnlyRepeats}
        query={query}
        onQuery={setQuery}
        visibleCount={visible.length}
      />

      <div className="min-h-0 flex-1">
        {visible.map((step) => (
          <Step
            key={step.stepId}
            domId={`${instanceId}-step-${step.stepId}`}
            step={step}
            config={config}
          />
        ))}

        {visible.length === 0 ? (
          <p className="px-3.5 py-8 text-center text-[12.5px] text-faint">
            {run.steps.length === 0
              ? "No steps yet. A running trial streams them in as they land."
              : `No step matches. ${run.steps.length} in this trajectory.`}
          </p>
        ) : null}
      </div>
    </div>
  );
}

/* ── header ───────────────────────────────────────────────────────────── */

function RunHeader({ run, showCost }: { run: DerivedRun; showCost: boolean }) {
  const { summary, shape } = run;

  return (
    <header className="shrink-0 border-b border-border-soft px-3.5 py-3">
      <div className="flex flex-wrap items-center gap-2">
        <span
          className={cn(
            "h-1.5 w-1.5 shrink-0 rounded-full",
            summary.retainedMetrics || summary.complete ? "bg-ok" : "pulse-dot bg-accent",
          )}
          aria-hidden
        />
        <EntityChip kind="agent" value={summary.agent} />
        {summary.agentVersion ? (
          <span className="font-mono text-[11px] text-faint">{summary.agentVersion}</span>
        ) : null}
        <EntityChip kind="model" value={summary.model ?? "no model"} />
        <div className="flex-1" />
        <Chip>{summary.schemaVersion}</Chip>
        <Chip tone={summary.retainedMetrics || summary.complete ? "neutral" : "accent"}>
          {summary.retainedMetrics ? "retained" : summary.complete ? "complete" : "streaming"}
        </Chip>
      </div>

      <dl className="mt-2.5 flex flex-wrap items-baseline gap-x-4 gap-y-1.5 font-mono text-[11.5px]">
        <Stat label="steps" value={String(summary.stepCount)} />
        <Stat label="tool calls" value={String(summary.toolCallCount)} />
        <Stat
          label="wall"
          value={summary.wallMs === null ? "—" : formatDuration(summary.wallMs)}
        />
        <Stat
          label="tokens"
          value={
            `${retainedTokenLabel(summary.promptTokens, summary.retainedMetrics, "prompt")}↓ ${retainedTokenLabel(summary.completionTokens, summary.retainedMetrics, "completion")}↑`
          }
          title={
            summary.cachedTokens === null
              ? undefined
              : `${summary.cachedTokens.toLocaleString()} cached (included in the input total, per Harbor's semantics)`
          }
        />
        {showCost ? (
          <Stat
            label="cost"
            value={retainedCostLabel(summary.costUsd, summary.retainedMetrics, "—")}
            tone="accent"
          />
        ) : null}
      </dl>

      {shape.repeatSteps.length > 0 ||
      shape.stallSteps.length > 0 ||
      shape.failureSteps.length > 0 ? (
        <div className="mt-2.5 flex flex-wrap gap-1.5">
          {shape.failureSteps.length > 0 ? (
            <Chip tone="err">{shape.failureSteps.length} failing tool results</Chip>
          ) : null}
          {shape.repeatSteps.length > 0 ? (
            <Chip tone="warn">
              {shape.repeatSteps.length} repeated
              {shape.longestRepeatStreak > 1 ? ` · ${shape.longestRepeatStreak} in a row` : ""}
            </Chip>
          ) : null}
          {shape.stallSteps.length > 0 && shape.stallThresholdMs !== null ? (
            <Chip tone="warn">
              {shape.stallSteps.length} stall
              {shape.stallSteps.length === 1 ? "" : "s"} over{" "}
              {formatDuration(shape.stallThresholdMs)}
            </Chip>
          ) : null}
        </div>
      ) : null}
    </header>
  );
}

function Stat({
  label,
  value,
  tone,
  title,
}: {
  label: string;
  value: string;
  tone?: "accent";
  title?: string;
}) {
  return (
    <div className="flex items-baseline gap-1.5" title={title}>
      <dt className="text-faint">{label}</dt>
      <dd className={cn("font-medium", tone === "accent" ? "text-accent" : "text-text")}>{value}</dd>
    </div>
  );
}

function compact(n: number): string {
  if (n < 1000) return String(n);
  if (n < 1_000_000) return `${(n / 1000).toFixed(n < 10_000 ? 1 : 0)}k`;
  return `${(n / 1_000_000).toFixed(1)}M`;
}

/* ── minimap ──────────────────────────────────────────────────────────── */

/**
 * One cell per step: height by tool-call count, colour by what went wrong.
 *
 * This is the answer to "the shape of a run should be legible at a glance".
 * A 42-step run with a five-call loop in the middle and a stall before the
 * final answer reads as a picture here and as a scroll everywhere else.
 */
function Minimap({ run, onSelect }: { run: DerivedRun; onSelect: (stepId: number) => void }) {
  const busiest = Math.max(1, ...run.steps.map((s) => s.toolCalls.length));

  if (run.steps.length === 0) return null;

  return (
    <div className="shrink-0 border-b border-border-soft bg-panel px-3.5 py-2.5">
      <div className="flex items-end gap-px overflow-x-auto" role="list" aria-label="Run shape">
        {run.steps.map((step) => {
          const height = 6 + Math.round((step.toolCalls.length / busiest) * 22);
          const tone = step.hasFailure
            ? "bg-err"
            : step.isStall
              ? "bg-warn"
              : step.isRepeat
                ? "bg-accent"
                : step.source === "agent"
                  ? "bg-muted"
                  : "bg-elev2";

          return (
            <button
              key={step.stepId}
              type="button"
              role="listitem"
              onClick={() => onSelect(step.stepId)}
              title={minimapTitle(step)}
              aria-label={minimapTitle(step)}
              className={cn(
                // Flexes to fill the column so a 12-step run and a 54-step
                // run both read as a profile rather than as a stub at the
                // left edge. The min-width keeps a long run from squeezing
                // its bars below the point where the colours are readable —
                // past that the strip scrolls instead.
                "min-w-[4px] max-w-[16px] flex-1 rounded-[1.5px] opacity-80 transition-opacity hover:opacity-100",
                tone,
              )}
              style={{ height }}
            />
          );
        })}
      </div>
      <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-[10px] text-faint">
        <Legend tone="bg-muted">agent step</Legend>
        <Legend tone="bg-elev2">scene</Legend>
        <Legend tone="bg-accent">repeated call</Legend>
        <Legend tone="bg-warn">stall</Legend>
        <Legend tone="bg-err">failing result</Legend>
        <span className="ml-auto">bar height = tool calls</span>
      </div>
    </div>
  );
}

function Legend({ tone, children }: { tone: string; children: string }) {
  return (
    <span className="flex items-center gap-1">
      <span className={cn("h-2 w-2 rounded-[1.5px]", tone)} aria-hidden />
      {children}
    </span>
  );
}

function minimapTitle(step: DerivedStep): string {
  const parts = [`step ${step.stepId} · ${step.source}`];
  if (step.toolCalls.length > 0) parts.push(`${step.toolCalls.length} tool calls`);
  if (step.elapsedMs !== null) parts.push(`+${formatDuration(step.elapsedMs)}`);
  if (step.hasFailure) parts.push("failing result");
  if (step.isRepeat) parts.push("repeated call");
  if (step.isStall) parts.push("stall");
  return parts.join(" · ");
}

/* ── filters ──────────────────────────────────────────────────────────── */

interface FilterBarProps {
  run: DerivedRun;
  present: readonly AtifSource[];
  sources: readonly AtifSource[];
  onToggleSource: (source: AtifSource) => void;
  tool: string | null;
  onTool: (tool: string | null) => void;
  onlyFailures: boolean;
  onOnlyFailures: (value: boolean) => void;
  onlyRepeats: boolean;
  onOnlyRepeats: (value: boolean) => void;
  query: string;
  onQuery: (value: string) => void;
  visibleCount: number;
}

function FilterBar({
  run,
  present,
  sources,
  onToggleSource,
  tool,
  onTool,
  onlyFailures,
  onOnlyFailures,
  onlyRepeats,
  onOnlyRepeats,
  query,
  onQuery,
  visibleCount,
}: FilterBarProps) {
  return (
    <div className="sticky top-0 z-10 flex shrink-0 flex-wrap items-center gap-1.5 border-b border-border bg-panel px-3.5 py-2">
      {present.map((source) => (
        <Toggle
          key={source}
          pressed={sources.includes(source)}
          onClick={() => onToggleSource(source)}
        >
          {source}
        </Toggle>
      ))}

      {run.shape.failureSteps.length > 0 ? (
        <Toggle pressed={onlyFailures} tone="err" onClick={() => onOnlyFailures(!onlyFailures)}>
          {`failures ${run.shape.failureSteps.length}`}
        </Toggle>
      ) : null}
      {run.shape.repeatSteps.length > 0 ? (
        <Toggle pressed={onlyRepeats} tone="warn" onClick={() => onOnlyRepeats(!onlyRepeats)}>
          {`repeats ${run.shape.repeatSteps.length}`}
        </Toggle>
      ) : null}

      {run.tools.length > 0 ? (
        <select
          aria-label="Filter by tool"
          value={tool ?? ""}
          onChange={(event) => onTool(event.target.value || null)}
          className="h-6 max-w-[190px] rounded-[5px] border border-field-border bg-elev px-1.5 font-mono text-[11px] text-muted"
        >
          <option value="">all tools</option>
          {run.tools.map((t) => (
            <option key={t.name} value={t.name}>
              {t.name} ({t.calls})
            </option>
          ))}
        </select>
      ) : null}

      <input
        type="search"
        value={query}
        onChange={(event) => onQuery(event.target.value)}
        placeholder="search steps, args, results…"
        aria-label="Search trajectory"
        className="h-6 min-w-[150px] flex-1 rounded-[5px] border border-field-border bg-elev px-2 font-mono text-[11px] text-text placeholder:text-faint"
      />

      <span className="shrink-0 font-mono text-[10.5px] text-faint">
        {visibleCount} / {run.steps.length}
      </span>
    </div>
  );
}

function Toggle({
  pressed,
  tone,
  onClick,
  children,
}: {
  pressed: boolean;
  tone?: "err" | "warn";
  onClick: () => void;
  children: string;
}) {
  return (
    <button
      type="button"
      aria-pressed={pressed}
      onClick={onClick}
      className={cn(
        "h-6 rounded-[5px] border px-2 font-mono text-[11px] transition-colors",
        pressed
          ? tone === "err"
            ? "border-err bg-err-dim text-err"
            : tone === "warn"
              ? "border-warn bg-warn-dim text-warn"
              : "border-accent bg-accent-dim text-accent"
          : "border-border text-faint hover:border-faint hover:text-muted",
      )}
    >
      {children}
    </button>
  );
}

/* ── one step ─────────────────────────────────────────────────────────── */

/** One step: its thinking, what it said, and what it called. */
function Step({
  domId,
  step,
  config,
}: {
  domId: string;
  step: DerivedStep;
  config: TrajectoryViewerConfig;
}) {
  const scene = step.source !== "agent";
  const [open, setOpen] = useState(!scene);
  const glyph = SOURCE_GLYPH[step.source];
  const dense = config.density === "dense";

  return (
    <article
      id={domId}
      className={cn(
        "border-b border-border-soft",
        step.hasFailure && "bg-err-dim",
        !step.hasFailure && step.isRepeat && "bg-warn-dim",
      )}
    >
      <div className={cn("flex gap-2.5 px-3.5", dense ? "py-1.5" : "py-2.5")}>
        {/* Fixed-width gutter keeps every message left edge aligned however
            many digits the step id or the elapsed clock grows to. */}
        <div className="w-[52px] shrink-0 pt-px text-right font-mono text-[10.5px] leading-[1.5] text-faint">
          <div>{step.stepId}</div>
          {step.elapsedMs !== null ? <div>+{formatDuration(step.elapsedMs)}</div> : null}
        </div>

        <Glyph tone={glyph.tone} size="lg" className="mt-px font-normal">
          {glyph.char}
        </Glyph>

        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-1.5">
            {step.trajectoryName ? <Chip>{step.trajectoryName}</Chip> : null}
            {scene ? (
              <button
                type="button"
                aria-expanded={open}
                onClick={() => setOpen((v) => !v)}
                className="section-label hover:text-muted"
              >
                {step.source} {open ? "▾" : "▸"}
              </button>
            ) : null}
            {/* `gapBeforeMs`, not `durationMs`: the stall is the silence that
                preceded this step, which is the thing `isStall` measured. */}
            {step.isStall && step.gapBeforeMs !== null ? (
              <Chip tone="warn">stalled {formatDuration(step.gapBeforeMs)} before this</Chip>
            ) : null}
            {step.isRepeat ? <Chip tone="warn">repeat</Chip> : null}
            {/* Reports the FINDING, not the UI's behaviour. "credential
                redacted" would read as "this artifact is clean" — it is not.
                Redaction here is render-time only; the stored trajectory is
                written verbatim and still serves the raw token. Saying so
                turns a cosmetic note into the actionable fact: something
                upstream leaked a credential into an artifact. */}
            {step.redacted ? (
              <Chip
                tone="err"
                title="This step's stored trajectory contains credential-shaped text. It is masked in this view only — the artifact on disk is unchanged, and scrubbing it at ingest is upstream work."
              >
                credential in artifact
              </Chip>
            ) : null}
          </div>

          {step.reasoning.trim() ? (
            <div className="-mx-3">
              <ThinkingRow payloadId={`${domId}-thinking`} name="thinking" text={step.reasoning} dense={dense} />
            </div>
          ) : null}

          {step.message ? (
            <p
              className={cn(
                "whitespace-pre-wrap text-[12.5px]",
                scene && "font-mono text-[11.5px] text-muted",
                // After the size: tailwind-merge 3.7.2 lets a later font size drop an earlier leading.
                "leading-relaxed",
                scene && !open && "line-clamp-2",
              )}
            >
              {step.message}
            </p>
          ) : null}

          {open || !scene ? (
            <>
              {step.toolCalls.map((call) => (
                <ToolCall key={call.id} call={call} config={config} />
              ))}
              {step.looseResults.map((result, i) => (
                <Payload key={i} text={result} clamp={config.resultClamp} failed={false} />
              ))}
            </>
          ) : null}
        </div>

        <div className="w-[72px] shrink-0 text-right font-mono text-[10.5px] leading-[1.5] text-faint">
          {step.completionTokens !== null ? <div>{compact(step.completionTokens)}↑</div> : null}
          {config.showCost && step.costUsd !== null ? (
            <div className="text-muted">{formatUsd(step.costUsd)}</div>
          ) : null}
        </div>
      </div>
    </article>
  );
}

/* ── one tool call ────────────────────────────────────────────────────── */

/** One call: its input, on one line when nothing is left out of it, and its result. */
function ToolCall({ call, config }: { call: DerivedToolCall; config: TrajectoryViewerConfig }) {
  const args = Object.entries(call.args);
  const inline = args.map(([k, v]) => `${k}=${preview(v)}`).join("  ");
  const cut = previewCuts(call.args, inline);

  return (
    <div className="mt-2 border-l-2 border-border pl-2.5">
      <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
        <span className="font-mono text-[12px] font-medium text-accent">{call.name}</span>
        {call.occurrence > 1 ? (
          <span
            className="font-mono text-[10.5px] text-warn"
            title="This exact call, with these exact arguments, was made earlier in the run."
          >
            ×{call.occurrence}
          </span>
        ) : null}
        {!cut && args.length > 0 ? (
          <span className="min-w-0 break-all font-mono text-[11px] text-faint">{inline}</span>
        ) : null}
      </div>

      {cut ? (
        <pre className="mt-1 max-h-[220px] overflow-auto rounded-[var(--radius)] border border-border bg-elev px-2.5 py-2 font-mono text-[11px] leading-[1.65] text-muted">
          {JSON.stringify(call.args, null, 2)}
        </pre>
      ) : null}

      {call.result !== null ? (
        <Payload text={call.result} clamp={config.resultClamp} failed={call.failed} open={config.expandResults} />
      ) : (
        <p className="mt-1 font-mono text-[10.5px] text-faint">no result recorded</p>
      )}
    </div>
  );
}

/** The longest string argument the one-line view shows whole. */
const PREVIEW_CHARS = 42;

/** Whether the one-line view leaves any of *args* out, so the whole input has to show. */
function previewCuts(args: Readonly<Record<string, unknown>>, line: string): boolean {
  return (
    line.length > 110 ||
    Object.values(args).some((v) =>
      typeof v === "string" ? v.length > PREVIEW_CHARS : v !== null && typeof v === "object",
    )
  );
}

/** One argument on the call's one-line view: long strings cut, objects and lists counted. */
function preview(value: unknown): string {
  if (typeof value === "string") {
    return value.length > PREVIEW_CHARS ? `"${value.slice(0, PREVIEW_CHARS)}…"` : `"${value}"`;
  }
  if (value === null || typeof value !== "object") return String(value);
  return Array.isArray(value) ? `[${value.length}]` : "{…}";
}

/* ── a payload that might be enormous ─────────────────────────────────── */

/**
 * Tool results in the real corpus run to tens of kilobytes. They are clamped
 * to a character budget rather than a line count, because one 40 KB JSON line
 * is the common case and `max-height` alone would leave the DOM carrying it.
 * The container scrolls horizontally; the page never does.
 */
function Payload({
  text,
  clamp,
  failed,
  open: initialOpen = false,
}: {
  text: string;
  clamp: number;
  failed: boolean;
  open?: boolean;
}) {
  const [open, setOpen] = useState(initialOpen);
  const oversized = text.length > clamp;
  const shown = open || !oversized ? text : `${text.slice(0, clamp)}…`;

  return (
    <div className="mt-1">
      <pre
        className={cn(
          "max-h-[300px] overflow-auto rounded-[var(--radius)] border px-2.5 py-2 font-mono text-[11px] leading-[1.65]",
          failed ? "border-err bg-err-dim text-text" : "border-border bg-elev text-muted",
        )}
      >
        {shown}
      </pre>
      {oversized ? (
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          className="mt-1 font-mono text-[10.5px] text-accent hover:underline"
        >
          {open ? "collapse" : `show all · ${formatBytes(text.length)}`}
        </button>
      ) : null}
    </div>
  );
}

function formatBytes(n: number): string {
  return n < 1024 ? `${n} B` : n < 1024 * 1024 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`;
}
