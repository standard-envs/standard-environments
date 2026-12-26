"use client";

import { useTranscriptReadState } from "@/lib/transcript-read";
import { TranscriptReadStatus } from "@/components/transcript-read-status";

import { displayModelName } from "@/lib/self-hosted";
import {
  formatWorkflowGatewayCost,
  retainedCostLabel,
  retainedTokenLabel,
} from "@/lib/retained-metrics";

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";

import type { Transcript, TranscriptStep } from "@/contracts";
import { ProseText, useRedacted } from "@/components/ui/prose-text";
import { ThinkingRow } from "@/components/ui/thinking-row";
import {
  outlineTrajectory,
  segmentTimeline,
  type SegmentPart,
} from "./trajectory-turns";
import { CREDENTIAL_SOURCE_LABEL } from "@/lib/credential-catalog";
import { cn, formatDuration } from "@/lib/utils";
import { followsAfterScroll, stayAtEnd, toEnd } from "@/lib/follow-end";

import type { ModuleProps } from "../types";
import type { TranscriptViewerConfig } from "./manifest";
import { effortLabel } from "@/lib/effort-label";
import { TEAM_HARNESS } from "@/lib/team-run";

type Props = ModuleProps<TranscriptViewerConfig, "transcript", never>;

/** A zero wall time means the source carried no timestamps, not an instant run. */
function formatWall(ms: number): string {
  return ms > 0 ? formatDuration(ms) : "—";
}

const COST_SOURCE_LABEL = {
  harbor_context: "Harbor context",
  atif_final_metrics: "ATIF final metrics",
  model_gateway_snapshot: "Model gateway snapshot",
  uploader_estimate: "estimated",
} as const;

const TIER_LABEL = {
  incremental: "parsed",
  snapshot: "parsed · snapshot",
  raw: "raw floor",
} as const;

/** Preserve known input and output subtotals when their complete scalar is absent. */
function formatTokens(value: number | null | undefined, label: string, retainedMetrics: Transcript["retainedMetrics"]) {
  if (label === "input" || label === "output") {
    const display = retainedTokenLabel(value ?? null, retainedMetrics, label === "input" ? "prompt" : "completion");
    return display === "—" ? null : `${display} ${label}`;
  }
  return value == null ? null : `${value.toLocaleString()} ${label}`;
}

/* ── the marks (principal, 2026-09-16): a wrench for a tool call, a brain for
   thinking, a person for the user, a document for system context, a speech
   mark for the agent's own words ─────────────────────────────────────── */

function WrenchIcon() {
  return (
    <svg viewBox="0 0 16 16" width="13" height="13" aria-label="tool call" role="img">
      <path
        fill="currentColor"
        d="M11.2 1.2a4 4 0 0 0-4.5 5.3L1.6 11.6a1.4 1.4 0 0 0 0 2l.8.8a1.4 1.4 0 0 0 2 0l5.1-5.1a4 4 0 0 0 5.3-4.5l-2.4 2.4-2.3-.6-.6-2.3 2.4-2.4a4 4 0 0 0-.7-.7z"
      />
    </svg>
  );
}

function PersonIcon() {
  return (
    <svg viewBox="0 0 16 16" width="13" height="13" aria-label="user" role="img">
      <circle cx="8" cy="5" r="3" fill="none" stroke="currentColor" strokeWidth="1.3" />
      <path
        fill="none"
        stroke="currentColor"
        strokeWidth="1.3"
        strokeLinecap="round"
        d="M2.5 14.5c.6-3 2.7-4.5 5.5-4.5s4.9 1.5 5.5 4.5"
      />
    </svg>
  );
}

function DocumentIcon() {
  return (
    <svg viewBox="0 0 16 16" width="13" height="13" aria-label="system context" role="img">
      <path
        fill="none"
        stroke="currentColor"
        strokeWidth="1.3"
        strokeLinejoin="round"
        d="M4 1.5h5l3 3v10H4z"
      />
      <path fill="none" stroke="currentColor" strokeWidth="1.3" d="M9 1.5v3h3M6 8h4M6 10.5h4" />
    </svg>
  );
}

function SpeechIcon() {
  return (
    <svg viewBox="0 0 16 16" width="13" height="13" aria-label="agent message" role="img">
      <path
        fill="none"
        stroke="currentColor"
        strokeWidth="1.3"
        strokeLinejoin="round"
        d="M2 3.5A1.5 1.5 0 0 1 3.5 2h9A1.5 1.5 0 0 1 14 3.5v6a1.5 1.5 0 0 1-1.5 1.5H7l-3.5 3v-3A1.5 1.5 0 0 1 2 9.5z"
      />
    </svg>
  );
}

/** Lines in *text* without allocating a line array. */
function countLines(text: string): number {
  let lines = 1;
  for (let at = text.indexOf("\n"); at >= 0; at = text.indexOf("\n", at + 1)) lines += 1;
  return lines;
}

/** Characters sampled from each end of a field, so a long collapsed result is never scanned whole. */
const FINGERPRINT_EDGE = 64;

// A redelivery that changes only the middle at the same length keeps this key, which
// is accepted: a live step is redelivered when a result or field arrives, which changes
// its length, and a same-length rewrite keeps the row's height, so the tail is unmoved.
/** *hash* mixed with *text*'s length and its first and last FINGERPRINT_EDGE characters. */
function mix(hash: number, text: string): number {
  let next = ((hash * 33) ^ text.length) >>> 0;
  const head = Math.min(text.length, FINGERPRINT_EDGE);
  for (let i = 0; i < head; i += 1) next = ((next * 33) ^ text.charCodeAt(i)) >>> 0;
  for (let i = Math.max(head, text.length - FINGERPRINT_EDGE); i < text.length; i += 1) {
    next = ((next * 33) ^ text.charCodeAt(i)) >>> 0;
  }
  return next;
}

/** A content key for the visible rows: a redelivered step whose fields grew or whose
 * ends changed (an empty result becoming `ok`) still counts as an update. */
function fingerprint(steps: readonly TranscriptStep[]): number {
  let hash = 5381;
  for (const step of steps) {
    for (const field of [step.id, step.detail, step.result ?? "", step.payload ?? ""]) {
      hash = mix(hash, field);
    }
    hash = ((hash * 33) ^ (step.failed ? 1 : 0)) >>> 0;
  }
  return hash;
}

/**
 * The nearest ancestor that can scroll, or the document; the module owns none.
 * Picked by overflow style alone: a panel that fits at mount overflows later.
 */
function scrollParent(node: HTMLElement | null): HTMLElement | null {
  let current = node?.parentElement ?? null;
  while (current) {
    const { overflowY } = getComputedStyle(current);
    if (overflowY === "auto" || overflowY === "scroll") return current;
    current = current.parentElement;
  }
  return (document.scrollingElement as HTMLElement | null) ?? null;
}

/**
 * One trial, turn by turn (ticket 140.B, reshaped in 414 from an approved
 * prototype).
 *
 * Every row is one thing that happened: a tool call with its input and result
 * one click away, a thought, a paragraph of narration, a chunk of raw output.
 * Nothing collapses behind a count. Turn headers stick while you scroll and
 * the active turn carries the live dot; the view follows the tail while the
 * trial runs until you scroll away, and a pill brings you back.
 */
export default function TranscriptViewer({ instanceId, config, data }: Props) {
  const transcript = data.transcript;
  const readState = useTranscriptReadState();
  const steps = useMemo(
    () =>
      config.showThinking
        ? transcript.steps
        : transcript.steps.filter((s) => s.kind !== "reasoning"),
    [transcript.steps, config.showThinking],
  );
  // Turns come from the whole timeline: hiding reasoning must not fuse two
  // turns whose only agent row between them was a thought.
  const outline = useMemo(() => outlineTrajectory(transcript.steps), [transcript.steps]);
  const turns = useMemo(
    () =>
      config.showThinking
        ? outline.turns
        : outline.turns.map((turn) => ({
            ...turn,
            rows: turn.rows.filter((row) => row.kind !== "reasoning"),
          })),
    [outline.turns, config.showThinking],
  );
  const segments = useMemo(
    () => segmentTimeline(turns, undefined, config.expandPayloads),
    [turns, config.expandPayloads],
  );
  const needsFinalAnswerFallback =
    transcript.finalAnswer !== undefined &&
    !steps.some((step) => step.kind === "final");

  const running = transcript.status === "running";
  const root = useRef<HTMLDivElement>(null);
  // The followed end: below what the transcript shows and above its new-steps button, which comes and goes.
  const tail = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const lastTop = useRef(Infinity);
  // A live step can come back under the same id with a longer result; the
  // row count alone would miss it, so the follow logic also watches this.
  const revision = useMemo(() => fingerprint(steps), [steps]);
  const seen = useRef(steps.length);
  const revised = useRef(revision);
  const mounted = useRef(false);
  const ran = useRef(running);
  const run = transcript.continues ?? transcript.trialId;
  const watched = useRef(run);
  const [unseen, setUnseen] = useState(0);

  useEffect(() => {
    const scroller = scrollParent(root.current);
    if (!scroller) return;
    /** Keep or drop following; a following reader has no unseen steps. */
    const onScroll = () => {
      follow.current = followsAfterScroll(scroller, follow.current, lastTop, tail.current);
      if (follow.current) setUnseen(0);
    };
    scroller.addEventListener("scroll", onScroll, { passive: true });
    return () => scroller.removeEventListener("scroll", onScroll);
  }, []);

  useLayoutEffect(/** Follow what a run adds, in the commit: before the browser reports a scroll of its own. */ () => {
    const another = watched.current !== run;
    const added = another ? 0 : steps.length - seen.current;
    const changed = !another && revision !== revised.current;
    seen.current = steps.length;
    revised.current = revision;
    watched.current = run;
    // Another trial shown in this view has not run here, and nothing in it is new, whatever ran before.
    if (another) {
      ran.current = false;
      setUnseen(0);
    }
    ran.current ||= running;
    if (!mounted.current) {
      // Opened mid-run: start at the tail, not at the oldest rows.
      mounted.current = true;
      const scroller = running ? scrollParent(root.current) : null;
      if (scroller) toEnd(scroller, lastTop, tail.current);
      return;
    }
    if (!ran.current) return;
    const scroller = scrollParent(root.current);
    // The run's end, and a step relabelled after it, change the height with nothing new to count.
    if (follow.current && scroller) toEnd(scroller, lastTop, tail.current);
    else if (added > 0 || changed) setUnseen((count) => count + Math.max(added, 1));
  }, [steps, revision, running, run]);

  useEffect(/** Keep a view that has run on the end when its panel changes size; one opened ended stays put. */ () => {
    const scroller = scrollParent(root.current);
    return stayAtEnd(scroller, /** Whether it ran and its reader still follows. */ () => ran.current && follow.current, lastTop, tail.current);
  }, []);

  const jump = useCallback(() => {
    const scroller = scrollParent(root.current);
    if (scroller) toEnd(scroller, lastTop, tail.current);
    follow.current = true;
    setUnseen(0);
  }, []);

  const tier = transcript.liveTier ? TIER_LABEL[transcript.liveTier] : null;
  const gatewayCostLabel = formatWorkflowGatewayCost(transcript.gatewayCost);
  const showFallbackCost =
    gatewayCostLabel === null &&
    (transcript.costUsd !== null ||
      Boolean(transcript.retainedMetrics) ||
      !transcript.hideMissingCost);
  const failure = transcript.attemptFailure ?? null;
  const terminalError = transcript.terminalError ?? null;
  const ending = transcript.ending;
  const ended = [ending?.teamEnded, [ending?.exceptionType, ending?.message].filter(Boolean).join(": ")]
    .filter(Boolean).join(" · ");
  // Calm only when no record says otherwise: an ending word that is not a finish warns, unknown ones too.
  const calm = !ending?.exceptionType && !ending?.message && (!ending?.teamEnded || ending.teamEnded.endsWith(" finished"));

  return (
    <div ref={root} className="relative">
      <div className="flex flex-wrap items-center gap-2.5 border-b border-border-soft px-3 py-2.5 font-mono text-[11.5px] text-muted">
        <span
          className={cn(
            "h-1.5 w-1.5 rounded-full",
            running ? "pulse-dot bg-accent" : transcript.status === "error" ? "bg-err" : "bg-ok",
          )}
        />
        <span>{transcript.status}</span>
        {transcript.lane ? (
          <>
            <Sep />
            <span>{transcript.lane}</span>
          </>
        ) : null}
        {transcript.phase ? (
          <>
            <Sep />
            <span>{transcript.phase} phase</span>
          </>
        ) : null}
        {tier ? (
          <>
            <Sep />
            <span
              className={cn(
                "rounded-full border px-1.5 py-px text-[10.5px] uppercase tracking-wide",
                transcript.liveTier === "raw"
                  ? "border-warn/50 bg-warn-dim text-warn"
                  : "border-accent/40 bg-accent-dim text-accent",
              )}
            >
              {tier}
            </span>
          </>
        ) : null}
        {transcript.model ? (
          <>
            <Sep />
            <span>{displayModelName(transcript.model)}</span>
          </>
        ) : null}
        {transcript.resolvedModel && transcript.resolvedModel !== transcript.model ? (
          <>
            <Sep />
            <span title="The model the CLI actually ran, from its trajectory.">
              → {displayModelName(transcript.resolvedModel)}
            </span>
          </>
        ) : null}
        <Sep />
        <span>{transcript.agent}</span>
        {transcript.agentVersionCheck === "mismatch" ? (
          <>
            <Sep />
            <span
              className="text-warn"
              title="The CLI's own trajectory reports a different release than the one pinned."
            >
              {`version mismatch: pinned ${transcript.agentVersion}, ran ${transcript.reportedAgentVersion}`}
            </span>
          </>
        ) : transcript.agentVersionCheck === "unverified" ? (
          <>
            <Sep />
            <span title="This trajectory does not carry the CLI's own version report.">
              version unverified
            </span>
          </>
        ) : (transcript.reportedAgentVersion ?? transcript.agentVersion) ? (
          // A neutral label on every trial with a version, pinned or not (the principal's
          // call); only mismatch and unverified above are verdicts.
          <>
            <Sep />
            <span>{`version ${transcript.reportedAgentVersion ?? transcript.agentVersion}`}</span>
          </>
        ) : null}
        {transcript.modelProvider ? (
          <>
            <Sep />
            <span>{transcript.modelProvider}</span>
          </>
        ) : null}
        {transcript.credentialSource !== "unknown" ? (
          <>
            <Sep />
            <span>{CREDENTIAL_SOURCE_LABEL[transcript.credentialSource]}</span>
          </>
        ) : null}
        {transcript.judge ? (
          <>
            <Sep />
            <span title="Judge backend, model, and effort">
              judge: {displayModelName(transcript.judge.backend)}
              {transcript.judge.model ? ` · ${displayModelName(transcript.judge.model)}` : ""}
              {transcript.judge.effort ? ` · ${effortLabel({ reasoningEffort: transcript.judge.effort })}` : ""}
            </span>
          </>
        ) : null}
        {config.showTimings ? (
          <>
            <Sep />
            <span>{formatWall(transcript.durationMs)}</span>
          </>
        ) : null}
        {Object.entries(transcript.tokens).map(([label, value]) => {
          const display = formatTokens(value, label, transcript.retainedMetrics);
          return display ? (
            <span key={label} className="text-faint">
              {display}
            </span>
          ) : null;
        })}
        {gatewayCostLabel !== null ? (
          <>
            <Sep />
            <span>{gatewayCostLabel}</span>
          </>
        ) : null}
        {showFallbackCost ? (
          <>
            <Sep />
            <span title={transcript.retainedMetrics?.pricing_basis ?? undefined}>{retainedCostLabel(transcript.costUsd, transcript.retainedMetrics, "cost not retained")}</span>
            {transcript.costMeasurementSource ? (
              <span className="text-faint">
                {COST_SOURCE_LABEL[transcript.costMeasurementSource]}
              </span>
            ) : null}
          </>
        ) : null}
      </div>

      {failure || terminalError ? (
        <div
          role="status"
          className="flex flex-wrap items-baseline gap-2.5 border-b border-err/40 bg-err-dim px-3 py-2 font-mono text-[11.5px]"
        >
          <span className="text-[10.5px] uppercase tracking-wide text-err">
            {failure ? `${failure.phase ? `${failure.phase} ` : ""}attempt failed` : "run error"}
          </span>
          <span>
            {failure ? `${failure.code}${failure.message ? `: ${failure.message}` : ""}` : terminalError}
          </span>
          {failure?.retryable ? <span className="text-faint">retryable</span> : null}
        </div>
      ) : null}

      {ended ? (
        <div
          role="status"
          aria-label="Run ended"
          className="flex flex-wrap items-baseline gap-2.5 border-b border-border-soft bg-elev px-3 py-2 font-mono text-[11.5px]"
        >
          <span className={cn("text-[10.5px] uppercase tracking-wide", calm ? "text-accent" : "text-warn")}>
            run ended
          </span>
          <span className="min-w-0 break-words">{ended}</span>
        </div>
      ) : null}

      {segments.map((segment, index) => (
        <LazySegment
          key={segment.id}
          // Each part draws a turn header when the chrome shows.
          rows={segment.lineCount + (outline.multiTurn || running ? segment.parts.length : 0)}
          eager={index === 0 || (running && index === segments.length - 1)}
        >
          {segment.parts.map((part) => (
            <Turn
              key={`${part.turn.id}:${part.continued ? "more" : "start"}`}
              instanceId={instanceId}
              part={part}
              chrome={outline.multiTurn || running}
              live={running && part.turn === turns[turns.length - 1]}
              config={config}
            />
          ))}
        </LazySegment>
      ))}

      {needsFinalAnswerFallback ? (
        <div className="border-b border-border-soft px-3 py-2">
          <div className="flex items-baseline gap-2.5">
            <span className="w-[13px] shrink-0 text-center font-mono text-ok">✓</span>
            <span className="font-mono text-[12px]">Final answer</span>
          </div>
          <div className="mt-1 pl-[23px] text-muted">
            <ProseText text={transcript.finalAnswer!} />
          </div>
        </div>
      ) : null}

      <TranscriptReadStatus state={readState} />

      {/* A team's steps are its seats' traces, listed apart from this transcript. */}
      {steps.length === 0 && !readState?.isPending && !readState?.error && transcript.agent !== TEAM_HARNESS ? (
        <p className="px-3 py-6 text-center text-[12.5px] text-faint">
          No steps recorded for this trial.
        </p>
      ) : null}

      <div ref={tail} />

      {unseen > 0 ? (
        <button
          type="button"
          onClick={jump}
          className="sticky bottom-3 mx-auto my-2 block rounded-full bg-accent px-3 py-1.5 font-mono text-[11.5px] text-accent-fg shadow-md"
        >
          ↓ {unseen} new step{unseen === 1 ? "" : "s"}
        </button>
      ) : null}
    </div>
  );
}

function Sep() {
  return <span className="text-faint">·</span>;
}

/** A row's height before its segment mounts; a mounted segment takes its real height. */
const ESTIMATED_ROW_PX = 32;
/** How far beyond the visible area a segment starts mounting. */
const MOUNT_MARGIN = "1500px 0px";

/** Whether this environment can watch segments come into view. */
function hasObserver(): boolean {
  return typeof IntersectionObserver !== "undefined";
}

/** Observer support never changes, so there is nothing to subscribe to. */
function noSubscription(): () => void {
  return () => {};
}

/** Mount nearby segments and retain measured space when their rows leave the viewport. */
function LazySegment({ rows, eager, children }: { rows: number; eager: boolean; children: React.ReactNode }) {
  const [near, setNear] = useState(false);
  const [height, setHeight] = useState(rows * ESTIMATED_ROW_PX);
  const canObserve = useSyncExternalStore(noSubscription, hasObserver, () => true);
  const shown = eager || near || !canObserve;
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!canObserve || !box.current) return;
    const observer = new IntersectionObserver(
      (entries) => setNear(entries.some((entry) => entry.isIntersecting)),
      { rootMargin: MOUNT_MARGIN },
    );
    observer.observe(box.current);
    return () => observer.disconnect();
  }, [canObserve]);
  useEffect(() => {
    if (!shown || !box.current || typeof ResizeObserver === "undefined") return;
    const node = box.current;
    const observer = new ResizeObserver(() => setHeight(node.getBoundingClientRect().height));
    observer.observe(node);
    return () => observer.disconnect();
  }, [shown]);
  return <div ref={box} aria-hidden={shown ? undefined : true} style={shown ? undefined : { height }}>{shown ? children : null}</div>;
}

/** A turn's part: a sticky header, its prelude, then every row on its own line. */
function Turn({
  instanceId,
  part,
  chrome,
  live,
  config,
}: {
  instanceId: string;
  part: SegmentPart;
  chrome: boolean;
  live: boolean;
  config: TranscriptViewerConfig;
}) {
  const turn = part.turn;
  return (
    <section>
      {chrome ? (
        <div className="sticky top-0 z-10 flex items-center gap-2 border-b border-border-soft bg-panel px-3 py-1 font-mono text-[10.5px] uppercase tracking-wide text-faint">
          <span
            className={cn("h-1.5 w-1.5 rounded-full", live ? "pulse-dot bg-accent" : "bg-border")}
          />
          <span>turn {turn.index}{part.continued ? " (continued)" : ""}</span>
          <span className="ml-auto normal-case tracking-normal tabular-nums">
            {turn.rows.length} step{turn.rows.length === 1 ? "" : "s"} · {turn.toolCalls} tool call
            {turn.toolCalls === 1 ? "" : "s"}
          </span>
        </div>
      ) : null}
      {part.prelude.map((step) => (
        <SetupRow key={step.id} instanceId={instanceId} step={step} config={config} />
      ))}
      {part.groups.map((group) =>
        group.kind === "output" ? (
          <OutputBlock
            key={group.steps[0]!.id}
            instanceId={instanceId}
            steps={group.steps}
            config={config}
            joinedBefore={group.joinedBefore}
            joinedAfter={group.joinedAfter}
            runDurationMs={group.runDurationMs}
          />
        ) : (
          <Row key={group.step.id} instanceId={instanceId} step={group.step} config={config} />
        ),
      )}
    </section>
  );
}

function Row({
  instanceId,
  step,
  config,
}: {
  instanceId: string;
  step: TranscriptStep;
  config: TranscriptViewerConfig;
}) {
  switch (step.kind) {
    case "setup":
      return <SetupRow instanceId={instanceId} step={step} config={config} />;
    case "tool":
      return <ToolRow instanceId={instanceId} step={step} config={config} />;
    case "reasoning":
      return <ReasoningRow instanceId={instanceId} step={step} config={config} />;
    case "output":
      return <OutputBlock instanceId={instanceId} steps={[step]} config={config} />;
    default:
      return <Prose instanceId={instanceId} step={step} config={config} />;
  }
}

/** Context that opened the turn: who asked, collapsed to a line. */
function SetupRow({
  instanceId,
  step,
  config,
}: {
  instanceId: string;
  step: TranscriptStep;
  config: TranscriptViewerConfig;
}) {
  const [open, setOpen] = useState(config.expandPayloads);
  const name = useRedacted(step.name);
  const user = /user/i.test(step.name);
  const dense = config.density === "dense";
  return (
    <div className={cn("border-b border-border-soft px-3", dense ? "py-1.5" : "py-2")}>
      <div className="flex items-baseline gap-2.5">
        <span className={cn("w-[13px] shrink-0", user ? "text-model" : "text-faint")}>
          {user ? <PersonIcon /> : <DocumentIcon />}
        </span>
        <span className="min-w-0 flex-1 font-mono text-[12px] text-muted">{name}</span>
        <Meta step={step} config={config} />
      </div>
      {step.detail ? (
        <div className="mt-0.5 pl-[23px] font-mono text-[11.5px] text-faint">{step.detail}</div>
      ) : null}
      {step.payload ? (
        <div className="mt-1 pl-[23px]">
          <button
            type="button"
            aria-expanded={open}
            onClick={() => setOpen((v) => !v)}
            className="font-mono text-[10.5px] uppercase tracking-wide text-faint hover:text-muted"
          >
            {open ? "− context" : "+ context"}
          </button>
          {open ? <Payload instanceId={instanceId} step={step} /> : null}
        </div>
      ) : null}
    </div>
  );
}

/** Agent narration or the final answer: markdown at full width. */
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
  const name = useRedacted(step.name);
  const dense = config.density === "dense";
  const final = step.kind === "final";
  const error = step.kind === "error";

  return (
    <div className={cn("border-b border-border-soft px-3", dense ? "py-1.5" : "py-2")}>
      <div className="flex items-baseline gap-2.5">
        <span
          className={cn(
            "w-[13px] shrink-0 text-center font-mono",
            final ? "text-ok" : error ? "text-err" : "text-muted",
          )}
        >
          {final ? "✓" : error ? "✗" : <SpeechIcon />}
        </span>
        <span className="min-w-0 flex-1 font-mono text-[12px]">{name}</span>
        <Meta step={step} config={config} />
      </div>
      {step.detail ? (
        <div className="mt-1 max-w-[74ch] pl-[23px] text-muted">
          <ProseText text={step.detail} />
        </div>
      ) : null}
      {step.payload ? (
        <div className="mt-1 pl-[23px]">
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

/** A transcript's thought as the shared row, with its token and time figures. */
function ReasoningRow({
  instanceId,
  step,
  config,
}: {
  instanceId: string;
  step: TranscriptStep;
  config: TranscriptViewerConfig;
}) {
  const name = useRedacted(step.name);
  return (
    <ThinkingRow
      payloadId={`${instanceId}-${step.id}-payload`}
      name={name}
      text={step.detail}
      dense={config.density === "dense"}
      initialOpen={config.expandPayloads}
      meta={<Meta step={step} config={config} />}
    />
  );
}

/**
 * One tool call, one line: the wrench, the tool's name, what it was given,
 * and how its result went. The full input and result are one click away.
 */
function ToolRow({
  instanceId,
  step,
  config,
}: {
  instanceId: string;
  step: TranscriptStep;
  config: TranscriptViewerConfig;
}) {
  const [open, setOpen] = useState(config.expandPayloads);
  const name = useRedacted(step.name);
  const expandable = Boolean(step.input || step.result || step.payload);
  const dense = config.density === "dense";
  const payloadId = `${instanceId}-${step.id}-payload`;
  // One newline scan per result, once: the browser already parsed every byte of it as
  // JSON before this row mounts, so the exact count costs less than that parse did.
  const resultLines = useMemo(() => (step.result ? countLines(step.result) : 0), [step.result]);
  const status =
    step.result === undefined
      ? step.input === undefined && step.payload
        ? null // a legacy row whose payload may already hold its result
        : "no result"
      : step.failed
        ? "failed"
        : resultLines > 1
          ? `${resultLines} lines`
          : "ok";
  const content = (
    <>
      <span className={cn("mt-px w-[13px] shrink-0", step.failed ? "text-err" : "text-accent")}>
        <WrenchIcon />
      </span>
      <span className="flex min-w-0 flex-1 items-baseline gap-2 font-mono text-[11.5px]">
        <span className="shrink-0 text-[12px]">{name}</span>
        <span className={cn("min-w-0 flex-1 text-muted", !open && "truncate")}>{step.detail}</span>
        {status ? (
          <span className={cn("shrink-0 text-[10.5px] tabular-nums", step.failed ? "text-err" : "text-faint")}>
            {status}
          </span>
        ) : null}
      </span>
      <Meta step={step} config={config} />
    </>
  );
  const rowClass = cn(
    "flex w-full gap-2.5 px-3 text-left text-[12.5px]",
    dense ? "py-1" : "py-1.5",
    expandable && "cursor-pointer hover:bg-elev",
  );

  return (
    <div className="border-b border-border-soft">
      {expandable ? (
        <button
          type="button"
          aria-expanded={open}
          aria-controls={open ? payloadId : undefined}
          className={rowClass}
          onClick={() => setOpen((value) => !value)}
        >
          {content}
        </button>
      ) : (
        <div className={rowClass}>{content}</div>
      )}
      {open && expandable ? (
        <div id={payloadId} className="pl-[38px] pr-3 pb-2">
          {step.input ? (
            <ToolText
              text={step.input}
              className="mb-1.5 max-h-[12.5em] rounded-[6px] border border-border-soft bg-panel px-2.5 py-1.5 leading-[1.5] text-muted"
            />
          ) : null}
          {step.result !== undefined ? (
            <ToolText
              text={step.result}
              className={cn(
                "max-h-[40em] border-l-2 px-2.5 py-1.5 leading-[1.5]",
                step.failed ? "border-err bg-err-dim text-text" : "border-border text-muted",
              )}
              label={
                <span className={cn("block font-mono text-[10.5px] uppercase tracking-wide", step.failed ? "text-err" : "text-faint")}>
                  {step.failed ? "result · failed" : "result"}
                </span>
              }
            />
          ) : null}
          {!step.input && step.result === undefined && step.payload ? (
            <ToolText
              text={step.payload}
              className="max-h-[40em] rounded-[6px] border border-border bg-panel px-3 py-2.5 leading-[1.7] text-muted"
            />
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

/** One expanded tool body in a fixed-height scrolling box, masked on mount. */
function ToolText({
  text,
  className,
  label,
}: {
  text: string;
  className: string;
  label?: React.ReactNode;
}) {
  const shown = useRedacted(text);
  return (
    <pre
      className={cn(
        "overflow-auto whitespace-pre-wrap break-words font-mono text-[11.5px]",
        className,
      )}
    >
      {label}
      {shown}
    </pre>
  );
}

/** A raw output chunk, masked when it mounts. */
function RawChunk({ id, label, text }: { id: string; label: string; text: string }) {
  return (
    <pre
      id={id}
      aria-label={label}
      className="inline whitespace-pre-wrap break-words font-mono"
    >
      {useRedacted(text)}
    </pre>
  );
}

/**
 * Raw agent output, inline and in sequence (414). The chunks are what the
 * heuristic lift folded from a log nobody wrote a row for; they read as the
 * agent's own words, in the order they were written, never as a pane apart.
 */
function OutputBlock({
  instanceId,
  steps,
  config,
  joinedBefore = false,
  joinedAfter = false,
  runDurationMs,
}: {
  instanceId: string;
  steps: readonly TranscriptStep[];
  config: TranscriptViewerConfig;
  /** A slice of a longer run: drawn as one panel with the slices beside it. */
  // Segments mount apart, so a slice cannot share a line box across one. A run splits
  // at a line end when one comes within a budget; only 400+ chunks with none wrap at
  // the boundary, and the text itself is unchanged.
  joinedBefore?: boolean;
  joinedAfter?: boolean;
  runDurationMs?: number;
}) {
  const last = steps[steps.length - 1]!;
  const durationMs = runDurationMs ?? steps.reduce((sum, step) => sum + step.durationMs, 0);
  return (
    <div
      data-output-slice
      className={cn(
        "px-3",
        joinedBefore ? "pt-0" : "pt-1.5",
        joinedAfter ? "pb-0" : "border-b border-border-soft pb-1.5",
      )}
    >
      <div className="flex gap-2.5">
        <span
          className={cn("w-[13px] shrink-0 text-center font-mono text-faint", joinedBefore && "invisible")}
        >
          ›
        </span>
        <div className="min-w-0 flex-1 font-mono text-[11.5px] leading-[1.55] text-muted">
          {steps.map((step) => (
            // Inline, so a chunk cut mid-word by a poll continues on the same line.
            <RawChunk
              key={step.id}
              id={`${instanceId}-${step.id}-output`}
              label="raw agent output"
              text={step.payload ?? step.detail}
            />
          ))}
        </div>
        {joinedAfter ? null : <Meta step={{ ...last, durationMs }} config={config} />}
      </div>
    </div>
  );
}

/** A step's cancel mark, its reported input, output and thinking tokens (zero included,
 * unreported left out) and its wall time; the config turns the last two on. */
function Meta({
  step,
  config,
}: {
  step: TranscriptStep;
  config: TranscriptViewerConfig;
}) {
  const tokenParts: string[] = [];
  if (config.showTokens && step.tokens) {
    if (step.tokens.input != null) tokenParts.push(`${step.tokens.input}↓`);
    if (step.tokens.output != null) tokenParts.push(`${step.tokens.output}↑`);
    if (step.tokens.thinking != null) tokenParts.push(`${step.tokens.thinking} thinking`);
  }
  return (
    <>
      {step.cancelled ? (
        <span className="shrink-0 font-mono text-[10.5px] text-warn">cancelled</span>
      ) : null}
      {tokenParts.length > 0 ? (
        <span className="shrink-0 font-mono text-[10.5px] text-faint">
          {tokenParts.join(" ")}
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
      className="mt-1 max-h-[40em] overflow-auto rounded-[var(--radius)] border border-border bg-panel px-3 py-2.5 font-mono text-[11.5px] leading-[1.7] text-muted"
    >
      {useRedacted(step.payload ?? "")}
    </pre>
  );
}

export type { Transcript };
