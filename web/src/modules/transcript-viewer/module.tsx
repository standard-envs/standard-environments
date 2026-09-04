"use client";

import { useEffect, useMemo, useRef, useState } from "react";

import type { StepKind, TranscriptStep } from "@/contracts";
import { Glyph } from "@/components/ui/chip";
import { Markdown } from "@/components/ui/markdown";
import {
  TOOL_RUN_COLLAPSE_THRESHOLD,
  outlineTrajectory,
  type TranscriptTurn,
} from "./trajectory-turns";
import { cn, formatDuration, formatUsd } from "@/lib/utils";

/** A zero wall time means the source carried no timestamps, not an instant run. */
function formatWall(ms: number): string {
  return ms > 0 ? formatDuration(ms) : "—";
}

import type { ModuleProps } from "../types";
import type { TranscriptViewerConfig } from "./manifest";

type Props = ModuleProps<TranscriptViewerConfig, "transcript", never>;

const GLYPH: Record<StepKind, { char: string; tone: "accent" | "faint" | "ok" | "err" }> = {
  setup: { char: "◇", tone: "faint" },
  tool: { char: "⚙", tone: "accent" },
  think: { char: "◇", tone: "faint" },
  final: { char: "✓", tone: "ok" },
  error: { char: "✗", tone: "err" },
  // Never rendered as a row: `output` steps are the terminal pane below.
  output: { char: "›", tone: "faint" },
};

const COST_SOURCE_LABEL = {
  harbor_context: "Harbor context",
  atif_final_metrics: "ATIF final metrics",
  model_gateway_snapshot: "Model gateway snapshot",
} as const;

function formatTokens(value: number | null, label: string) {
  return value === null ? null : `${value.toLocaleString()} ${label}`;
}

/**
 * One trial, turn by turn (ticket 140.B).
 *
 * Three registers and no fourth: agent prose is markdown at full width, tool
 * calls are one dense mono line each (a run of more than three collapses
 * behind its count), and setup/context stays the collapsed one-liner it was.
 * No bubbles and no cards — separation is hairlines and the mono/sans
 * distinction, which is what keeps a forty-step run readable in one screen.
 */
export default function TranscriptViewer({ instanceId, config, data }: Props) {
  const transcript = data.transcript;
  const steps = useMemo(
    () =>
      config.showThinking
        ? transcript.steps
        : // `output` is exempt from the thinking filter on purpose. For an
          // agent on the raw streaming floor it is the *only* thing the
          // transcript contains, and hiding it left the trial page showing
          // nothing for every agent but codex (ticket 137).
          transcript.steps.filter((s) => s.kind !== "think"),
    [transcript.steps, config.showThinking],
  );
  const outline = useMemo(() => outlineTrajectory(steps), [steps]);
  const needsFinalAnswerFallback =
    transcript.finalAnswer !== undefined &&
    !steps.some((step) => step.kind === "final");

  const running = transcript.status === "running";

  return (
    <div>
      <div className="flex flex-wrap items-center gap-2.5 border-b border-border-soft px-3 py-2.5 font-mono text-[11.5px] text-muted">
        <span
          className={cn(
            "h-1.5 w-1.5 rounded-full",
            running ? "pulse-dot bg-accent" : transcript.status === "error" ? "bg-err" : "bg-ok",
          )}
        />
        <span>{transcript.status}</span>
        <Sep />
        <span>{transcript.model}</span>
        <Sep />
        <span>{transcript.agent}</span>
        {transcript.modelProvider ? (
          <>
            <Sep />
            <span>{transcript.modelProvider}</span>
          </>
        ) : null}
        {config.showTimings ? (
          <>
            <Sep />
            <span>{formatWall(transcript.durationMs)}</span>
          </>
        ) : null}
        {Object.entries(transcript.tokens).map(([label, value]) => {
          const display = formatTokens(value, label);
          return display ? (
            <span key={label} className="text-faint">
              {display}
            </span>
          ) : null;
        })}
        <Sep />
        {transcript.costUsd === null ? (
          <span>cost not retained</span>
        ) : (
          <span>{formatUsd(transcript.costUsd)}{running ? " estimated" : ""}</span>
        )}
        {transcript.costMeasurementSource ? (
          <span className="text-faint">
            {COST_SOURCE_LABEL[transcript.costMeasurementSource]}
          </span>
        ) : null}
      </div>

      {outline.turns.map((turn) => (
        <Turn
          key={turn.id}
          instanceId={instanceId}
          turn={turn}
          chrome={outline.multiTurn}
          config={config}
        />
      ))}

      {outline.output.length > 0 ? (
        <OutputPane instanceId={instanceId} steps={outline.output} running={running} />
      ) : null}

      {needsFinalAnswerFallback ? (
        <div className="border-b border-border-soft px-3 py-2">
          <div className="flex items-baseline gap-2.5">
            <Glyph tone="ok" size="lg" className="font-normal">
              ✓
            </Glyph>
            <span className="font-mono text-[12px]">Final answer</span>
          </div>
          <div className="mt-1 pl-[19px] text-muted">
            <Markdown>{transcript.finalAnswer!}</Markdown>
          </div>
        </div>
      ) : null}

      {steps.length === 0 ? (
        <p className="px-3 py-6 text-center text-[12.5px] text-faint">
          No steps recorded for this trial.
        </p>
      ) : null}
    </div>
  );
}

function Sep() {
  return <span className="text-faint">·</span>;
}

/** A turn: its prelude, then its beats. Chrome only when there are several. */
function Turn({
  instanceId,
  turn,
  chrome,
  config,
}: {
  instanceId: string;
  turn: TranscriptTurn;
  chrome: boolean;
  config: TranscriptViewerConfig;
}) {
  return (
    <section>
      {chrome ? (
        <div className="flex items-baseline gap-2 border-b border-border-soft bg-panel px-3 py-1 font-mono text-[10.5px] uppercase tracking-wide text-faint">
          turn {turn.index}
        </div>
      ) : null}
      {turn.prelude.map((step) => (
        <Step key={step.id} instanceId={instanceId} step={step} config={config} />
      ))}
      {turn.blocks.map((block) =>
        block.kind === "prose" ? (
          <Prose
            key={block.step.id}
            instanceId={instanceId}
            step={block.step}
            config={config}
          />
        ) : (
          <ToolRun
            key={block.steps[0]?.id}
            instanceId={instanceId}
            steps={block.steps}
            config={config}
          />
        ),
      )}
    </section>
  );
}

/**
 * Agent prose. Markdown at full width, with the step's own label above it —
 * the label is what makes "which of these paragraphs is the final answer"
 * answerable without a bubble or a colour.
 */
function Prose({
  instanceId,
  step,
  config,
}: {
  instanceId: string;
  step: TranscriptStep;
  config: TranscriptViewerConfig;
}) {
  const [open, setOpen] = useState(config.expandPayloads);
  const glyph = GLYPH[step.kind];
  const dense = config.density === "dense";

  return (
    <div className={cn("border-b border-border-soft px-3", dense ? "py-1.5" : "py-2")}>
      <div className="flex items-baseline gap-2.5">
        <Glyph tone={glyph.tone} size="lg" className="font-normal">
          {glyph.char}
        </Glyph>
        <span className="min-w-0 flex-1 font-mono text-[12px]">{step.name}</span>
        <Meta step={step} config={config} />
      </div>
      {step.detail ? (
        <div className="mt-1 pl-[19px] text-muted">
          <Markdown>{step.detail}</Markdown>
        </div>
      ) : null}
      {step.payload ? (
        <div className="mt-1 pl-[19px]">
          <button
            type="button"
            aria-expanded={open}
            onClick={() => setOpen((v) => !v)}
            className="font-mono text-[10.5px] uppercase tracking-wide text-faint hover:text-muted"
          >
            {open ? "− detail" : "+ detail"}
          </button>
          {open ? <Payload instanceId={instanceId} step={step} /> : null}
        </div>
      ) : null}
    </div>
  );
}

/**
 * A run of tool calls. Four or more collapse behind their count: the docx
 * complaint was that command noise buries the narrative, and a run of forty
 * `bash` calls is one line until someone asks for it.
 */
function ToolRun({
  instanceId,
  steps,
  config,
}: {
  instanceId: string;
  steps: readonly TranscriptStep[];
  config: TranscriptViewerConfig;
}) {
  const collapsible = steps.length > TOOL_RUN_COLLAPSE_THRESHOLD;
  const [open, setOpen] = useState(!collapsible);
  const names = useMemo(
    () => [...new Set(steps.map((step) => step.name))].join(" · "),
    [steps],
  );

  return (
    <div>
      {collapsible ? (
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
          className="flex w-full items-baseline gap-2.5 border-b border-border-soft px-3 py-1.5 text-left hover:bg-elev"
        >
          <Glyph tone="accent" size="lg" className="font-normal">
            ⚙
          </Glyph>
          <span className="shrink-0 font-mono text-[12px]">
            {steps.length} tool calls
          </span>
          <span className="min-w-0 flex-1 truncate font-mono text-[11.5px] text-faint">
            {names}
          </span>
          <span className="shrink-0 font-mono text-[10.5px] text-faint">
            {open ? "−" : "+"}
          </span>
        </button>
      ) : null}
      {open ? (
        <div className={cn(collapsible && "ml-3 border-l border-border")}>
          {steps.map((step) => (
            <Step key={step.id} instanceId={instanceId} step={step} config={config} />
          ))}
        </div>
      ) : null}
    </div>
  );
}

/**
 * Raw agent output, as a terminal.
 *
 * Principal ruling, 2026-08-27: "Raw agent output renders as a terminal-style
 * monospace pane; structured agents keep step rows." So the chunks are joined
 * back into the one continuous stream they were cut out of rather than being
 * presented as N truncated rows — the cut points are an artifact of how often
 * the worker polled the file, and they carry no meaning at all.
 *
 * It follows the tail while the trial runs, and stops following the moment the
 * reader scrolls up: a pane that yanks you back to the bottom while you are
 * reading is worse than one that does not move.
 */
function OutputPane({
  instanceId,
  steps,
  running,
}: {
  instanceId: string;
  steps: readonly TranscriptStep[];
  running: boolean;
}) {
  const pane = useRef<HTMLPreElement>(null);
  const follow = useRef(true);
  const text = useMemo(
    () => steps.map((step) => step.payload ?? step.detail).join(""),
    [steps],
  );

  useEffect(() => {
    const node = pane.current;
    if (node && follow.current) node.scrollTop = node.scrollHeight;
  }, [text]);

  return (
    <div className="border-b border-border-soft">
      <div className="flex items-center gap-2 px-3 pt-2.5 font-mono text-[10.5px] uppercase tracking-wide text-faint">
        <span>agent output</span>
        {running ? <span className="pulse-dot h-1 w-1 rounded-full bg-accent" /> : null}
      </div>
      <pre
        ref={pane}
        id={`${instanceId}-output`}
        aria-label="raw agent output"
        onScroll={(event) => {
          const node = event.currentTarget;
          follow.current =
            node.scrollHeight - node.scrollTop - node.clientHeight < 24;
        }}
        className="mx-3 my-2.5 max-h-[60vh] overflow-auto whitespace-pre-wrap break-words rounded-[var(--radius)] border border-border bg-panel px-3 py-2.5 font-mono text-[11.5px] leading-[1.55] text-muted"
      >
        {text}
      </pre>
    </div>
  );
}

/** One dense line: glyph, name, a one-line detail, expandable to the payload. */
function Step({
  instanceId,
  step,
  config,
}: {
  instanceId: string;
  step: TranscriptStep;
  config: TranscriptViewerConfig;
}) {
  const [open, setOpen] = useState(config.expandPayloads);
  const glyph = GLYPH[step.kind];
  const hasPayload = Boolean(step.payload);
  const dense = config.density === "dense";
  const payloadId = `${instanceId}-${step.id}-payload`;
  const content = (
    <>
      <Glyph tone={glyph.tone} size="lg" className="mt-px font-normal">
        {glyph.char}
      </Glyph>
      <div className="min-w-0 flex-1">
        <div className="font-mono text-[12px]">{step.name}</div>
        <div
          className={cn(
            "mt-0.5 font-mono text-[11.5px] text-faint",
            !open && "truncate",
          )}
        >
          {step.detail}
        </div>
      </div>
      <Meta step={step} config={config} />
    </>
  );
  const rowClass = cn(
    "flex w-full gap-2.5 px-3 text-left text-[12.5px]",
    dense ? "py-1.5" : "py-2",
    hasPayload && "cursor-pointer hover:bg-elev",
  );

  return (
    <div className="border-b border-border-soft">
      {hasPayload ? (
        <button
          type="button"
          aria-expanded={open}
          aria-controls={payloadId}
          className={rowClass}
          onClick={() => setOpen((value) => !value)}
        >
          {content}
        </button>
      ) : (
        <div className={rowClass}>{content}</div>
      )}

      {open && step.payload ? (
        <div className="pl-3">
          <Payload instanceId={instanceId} step={step} />
        </div>
      ) : null}
    </div>
  );
}

function Meta({
  step,
  config,
}: {
  step: TranscriptStep;
  config: TranscriptViewerConfig;
}) {
  return (
    <>
      {config.showTokens && step.tokens ? (
        <span className="shrink-0 font-mono text-[10.5px] text-faint">
          {step.tokens.input}↓ {step.tokens.output}↑
        </span>
      ) : null}
      {config.showTimings ? (
        <span className="shrink-0 font-mono text-[10.5px] text-faint">
          {formatWall(step.durationMs)}
        </span>
      ) : null}
    </>
  );
}

function Payload({ instanceId, step }: { instanceId: string; step: TranscriptStep }) {
  return (
    <pre
      id={`${instanceId}-${step.id}-payload`}
      className="mx-3 mb-2.5 overflow-x-auto rounded-[var(--radius)] border border-border bg-panel px-3 py-2.5 font-mono text-[11.5px] leading-[1.7] text-muted"
    >
      {step.payload}
    </pre>
  );
}
