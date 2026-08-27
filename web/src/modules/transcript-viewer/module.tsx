"use client";

import { useEffect, useMemo, useRef, useState } from "react";

import type { StepKind, TranscriptStep } from "@/contracts";
import { Glyph } from "@/components/ui/chip";
import { cn, formatDuration, formatUsd } from "@/lib/utils";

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
  const rows = useMemo(() => steps.filter((s) => s.kind !== "output"), [steps]);
  const output = useMemo(() => steps.filter((s) => s.kind === "output"), [steps]);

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
        {config.showTimings ? (
          <>
            <Sep />
            <span>{formatDuration(transcript.durationMs)}</span>
          </>
        ) : null}
        <Sep />
        <span>{formatUsd(transcript.costUsd)}{running ? " estimated" : ""}</span>
      </div>

      {rows.map((step) => (
        <Step
          key={step.id}
          instanceId={instanceId}
          step={step}
          config={config}
        />
      ))}

      {output.length > 0 ? (
        <OutputPane instanceId={instanceId} steps={output} running={running} />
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

  return (
    <div className="border-b border-border-soft">
      <div
        className={cn(
          "flex gap-2.5 px-3 text-[12.5px]",
          dense ? "py-1.5" : "py-2",
          hasPayload && "cursor-pointer hover:bg-elev",
        )}
        onClick={hasPayload ? () => setOpen((v) => !v) : undefined}
      >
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
        {config.showTokens && step.tokens ? (
          <span className="shrink-0 font-mono text-[10.5px] text-faint">
            {step.tokens.input}↓ {step.tokens.output}↑
          </span>
        ) : null}
        {config.showTimings ? (
          <span className="shrink-0 font-mono text-[10.5px] text-faint">
            {formatDuration(step.durationMs)}
          </span>
        ) : null}
      </div>

      {open && step.payload ? (
        <pre
          id={`${instanceId}-${step.id}-payload`}
          className="mx-3 mb-2.5 overflow-x-auto rounded-[var(--radius)] border border-border bg-panel px-3 py-2.5 font-mono text-[11.5px] leading-[1.7] text-muted"
        >
          {step.payload}
        </pre>
      ) : null}
    </div>
  );
}
