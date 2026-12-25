"use client";

import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { useLiveTranscript } from "@/data/hooks";
import { isLiveTrialReference } from "@/data/trial-stream";
import { redactSecrets } from "@/lib/atif";
import { followsAfterScroll, stayAtEnd, toEnd } from "@/lib/follow-end";
import { cn } from "@/lib/utils";

/** One line that opens with a time, with every line below it that does not. */
export interface LogEntry {
  /** The time, up to the source. */
  readonly head: string;
  readonly source: string | null;
  readonly rest: string;
}

/** `10:00:01  planner  says  …`, a date before the time or not; no time is `--:--:--`. */
const ENTRY = /^((?:\d{4}-\d\d-\d\d\s+)?(?=\S*(?:\d\d|--):(?:\d\d|--))\S+\s+)(\S+)/;
/** Entries drawn as one unit, so a new line redraws only the last of them. */
const ENTRIES_PER_BLOCK = 100;

/** Cut a log's text into its entries; a line before the first time stands alone, with no source. */
export function logEntries(text: string): LogEntry[] {
  if (!text) return [];
  const entries: { head: string; source: string | null; rest: string }[] = [];
  for (const line of text.replace(/\n$/, "").split("\n")) {
    const opens = ENTRY.exec(line);
    const last = entries.at(-1);
    if (opens) entries.push({ head: opens[1]!, source: opens[2]!, rest: line.slice(opens[0].length) });
    else if (last?.source) last.rest += `\n${line}`;
    else entries.push({ head: "", source: null, rest: line });
  }
  return entries;
}

/** Draw one block, masked as a transcript is; its text decides whether it is drawn again. */
const LogBlock = memo(function LogBlock({ text }: { text: string }) {
  return logEntries(redactSecrets(text)).map((entry, index) => (
    <div key={index} className="min-h-[1lh]">
      <span className="text-faint">{entry.head}</span>
      <span className="font-semibold text-accent">{entry.source}</span>
      {entry.rest}
    </div>
  ));
});

interface LiveLogProps {
  trialId: string;
  devUserId: string;
  running: boolean;
  cancel: ReactNode;
  /** Called once the log has a line. */
  onText?: () => void;
}

/**
 * The log a task names with `live_log`, as its run writes it (ADR-0097). It streams only
 * while mounted, from the first line each time; an ended run replays the same address.
 */
export function LiveLog({ trialId, ...view }: LiveLogProps) {
  const [reference, setReference] = useState(trialId);
  const [lost, setLost] = useState<string>();
  // An open stream carries its run's end: the stored id opens the log anew only when that stream was lost.
  const nowStored = isLiveTrialReference(reference) && !isLiveTrialReference(trialId);
  if (reference !== trialId && (lost === reference || !nowStored)) setReference(trialId);
  return <LogView key={reference} reference={reference} onLost={setLost} {...view} />;
}

/** One reference's log: its stream, the picked source and the reader's place. */
function LogView({ reference, devUserId, running, cancel, onText, onLost }: Omit<LiveLogProps, "trialId"> & {
  reference: string;
  onLost: (reference: string) => void;
}) {
  const { steps, error, isPending, transcript } = useLiveTranscript(reference, devUserId);
  const [only, setOnly] = useState<string | null>(null);
  // The request a stream opens on and the grader's output are not the log's.
  const entries = useMemo(
    () => logEntries((steps ?? []).map((step) => step.source === "agent" ? step.message ?? "" : "").join("")),
    [steps],
  );
  const sources = useMemo(
    () => [...new Set(entries.flatMap((entry) => entry.source ?? []))],
    [entries],
  );
  const blocks = useMemo(() => {
    const shown = only === null ? entries : entries.filter((entry) => entry.source === only);
    const texts: string[] = [];
    for (let at = 0; at < shown.length; at += ENTRIES_PER_BLOCK) {
      texts.push(shown.slice(at, at + ENTRIES_PER_BLOCK)
        .map((entry) => `${entry.head}${entry.source ?? ""}${entry.rest}`).join("\n"));
    }
    return texts;
  }, [entries, only]);
  /** Why the live text stops short: too long to stream on, or the connection is gone. */
  const notice = transcript?.steps.find((step) => step.id === "notice:degraded" || step.id === "notice:disconnected");
  const lost = Boolean(error) || Boolean(transcript?.steps.some((step) => step.id === "notice:disconnected"));
  useEffect(() => { if (lost) onLost(reference); }, [lost, onLost, reference]);
  const hasText = entries.length > 0;
  useEffect(() => { if (hasText) onText?.(); }, [hasText, onText]);

  // A log opened while it runs stays at its newest line, past the run's end, until the reader scrolls up.
  const box = useRef<HTMLDivElement>(null);
  const openedLive = useRef(running);
  const follow = useRef(running);
  const lastTop = useRef(Infinity);
  useLayoutEffect(() => {
    if (follow.current && box.current) toEnd(box.current, lastTop);
  }, [blocks]);
  useEffect(/** Stay on the end when the box gets shorter, as when the row above it grows at run end. */ () => {
    return stayAtEnd(box.current, /** Whether the reader still follows. */ () => follow.current, lastTop);
  }, []);

  return (
    <section aria-label="Live log" className="flex h-full min-h-0 flex-col">
      <div className="flex shrink-0 flex-wrap items-center gap-1.5 border-b border-border-soft px-3 py-2">
        <div role="group" aria-label="Show lines from" className="flex flex-wrap items-center gap-1">
          {sources.length > 0 ? [null, ...sources].map((source) => (
            <Button
              key={source ?? ""}
              size="sm"
              variant="ghost"
              aria-pressed={only === source}
              className={cn(only === source && "bg-elev2 text-text")}
              onClick={() => setOnly(source)}
            >
              {source ?? "All"}
            </Button>
          )) : null}
        </div>
        <div className="flex-1" />
        {cancel}
      </div>
      {error ? <p role="alert" className="px-3 py-2 text-xs text-err">Could not load the live log: {error.message}</p> : null}
      {notice?.kind === "setup" ? <p role="status" className="px-3 py-2 text-xs text-warn">{notice.detail}</p> : null}
      {blocks.length === 0 && !error ? (
        <p role="status" className="px-3 py-2 text-xs text-muted">
          {isPending ? "Loading the log…" : running ? "Waiting for the first lines." : "This run streamed no log."}
        </p>
      ) : null}
      <div
        ref={box}
        data-testid="live-log-text"
        className="min-h-0 flex-1 overflow-y-auto whitespace-pre-wrap break-words px-3 py-2 font-mono text-[11.5px] leading-relaxed"
        onScroll={/** Keep or drop following. */ ({ currentTarget }) => {
          follow.current = openedLive.current && followsAfterScroll(currentTarget, follow.current, lastTop);
        }}
      >
        {blocks.map((text, index) => <LogBlock key={index} text={text} />)}
      </div>
    </section>
  );
}
