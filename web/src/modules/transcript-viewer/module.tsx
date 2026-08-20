"use client";

import { useMemo, useState } from "react";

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
};

export default function TranscriptViewer({ instanceId, config, data }: Props) {
  const transcript = data.transcript;
  const steps = useMemo(
    () =>
      config.showThinking
        ? transcript.steps
        : transcript.steps.filter((s) => s.kind !== "think"),
    [transcript.steps, config.showThinking],
  );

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

      {steps.map((step) => (
        <Step
          key={step.id}
          instanceId={instanceId}
          step={step}
          config={config}
        />
      ))}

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
