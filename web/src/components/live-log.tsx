"use client";

import { useQuery } from "@tanstack/react-query";
import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { DownloadTrace } from "@/components/download-trace";
import { teamTracesQuery } from "@/components/team-transcripts";
import { Button } from "@/components/ui/button";
import { useLiveTranscript } from "@/data/hooks";
import { fetchTrialTrace, fetchTrialTraceDownload, isLiveTrialReference, taskLogOf } from "@/data/trial-stream";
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

/** Draw one block, masked as a transcript is; its text decides whether it is drawn again. The browser
 *  lays it out only near the view, unless it is *atEnd*, where a following reader needs its real height. */
const LogBlock = memo(function LogBlock({ text, atEnd }: { text: string; atEnd: boolean }) {
  return (
    // Review (PR 4823, JEf29), shown invalid: `auto` caches wrapped height after layout, and browser scroll anchoring
    // held 0px drift across +7475px block realization in headless Chromium; manual JS scroll math fights it.
    <div
      className={cn(!atEnd && "[content-visibility:auto]")}
      style={{ containIntrinsicBlockSize: `auto ${text.split("\n").length}lh` }}
    >
      {logEntries(redactSecrets(text)).map((entry, index) => (
        <div key={index} className="min-h-[1lh]">
          <span className="text-faint">{entry.head}</span>
          <span className="font-semibold text-accent">{entry.source}</span>
          {entry.rest}
        </div>
      ))}
    </div>
  );
});

interface LiveLogProps {
  trialId: string;
  devUserId: string;
  running: boolean;
  cancel: ReactNode;
  /** Called once the log has a line. */
  onText?: () => void;
  /** Called when the run's log ended without one. */
  onEmpty?: () => void;
}

/**
 * The log a task names with `live_log`, as its run writes it (ADR-0097). It streams only
 * while mounted, from the first line each time; an ended run's is read from its stored file.
 */
export function LiveLog({ trialId, ...view }: LiveLogProps) {
  const [reference, setReference] = useState(trialId);
  const [lost, setLost] = useState<string>();
  // An open stream carries its run's end: the stored id opens the log anew only when that stream was lost.
  const nowStored = isLiveTrialReference(reference) && !isLiveTrialReference(trialId);
  if (reference !== trialId && (lost === reference || !nowStored)) setReference(trialId);
  return <LogOf key={reference} reference={reference} onLost={setLost} {...view} />;
}

interface LogOfProps extends Omit<LiveLogProps, "trialId"> {
  reference: string;
  onLost: (reference: string) => void;
}

/** One reference's log: the file of a run that had ended when it was opened, else its stream. */
function LogOf(view: LogOfProps) {
  const { reference, devUserId, running, cancel, onText } = view;
  // Set once: the end of a run never takes an open stream, and the reader's place in it, away.
  const [ended] = useState(!running && !isLiveTrialReference(reference));
  const traces = useQuery({ ...teamTracesQuery(reference, devUserId), enabled: ended });
  const file = ended ? taskLogOf(traces.data) : undefined;
  if (ended && traces.isPending) return <LogText text="" running={false} empty={LOADING} actions={cancel} />;
  // Only a list that answered without a log says that none was stored.
  if (ended && traces.error && !traces.data) {
    return (
      <LogText text="" running={false} empty={null}>
        <LogError error={traces.error} onRetry={() => void traces.refetch()} />
      </LogText>
    );
  }
  if (file) return <StoredLog trialId={reference} devUserId={devUserId} name={file.name} onText={onText} />;
  return <StreamedLog {...view} />;
}

const LOADING = "Loading the log…";

/** Why a stored log is not shown, and a button that reads it again. */
function LogError({ error, onRetry }: { error: Error; onRetry: () => void }) {
  return (
    <p role="alert" className="px-3 py-2 text-xs text-err">
      Could not load the log: {error.message}{" "}
      <button type="button" className="text-accent underline" onClick={onRetry}>Retry</button>
    </p>
  );
}

/** The log *name* a run stored. One read brings it whole, or its last 4 MiB, and the rest when the reader asks. */
export function StoredLog({ trialId, devUserId, name, onText }: {
  trialId: string;
  devUserId: string;
  name: string;
  onText?: () => void;
}) {
  const log = useQuery({
    // Review finding (`TraceBody` shares this key), shown invalid: the list holds one row per
    // name, so a page draws a file here or there, never both.
    queryKey: ["trial", trialId, "trace", name, devUserId],
    queryFn: ({ signal }) => fetchTrialTrace(trialId, name, signal, { taskLog: true }),
    // As any whole trace, it leaves memory once it is closed.
    gcTime: 0,
  });
  const whole = useQuery({
    queryKey: ["trial", trialId, "trace", name, devUserId, "whole"],
    queryFn: async ({ signal }) => (await fetchTrialTraceDownload(trialId, name, signal, { taskLog: true })).blob.text(),
    enabled: false,
    gcTime: 0,
  });
  const cut = log.data?.truncated === true && whole.data === undefined;
  const failed = [log, whole].find((read) => read.error && read.data === undefined);
  return (
    <LogText
      text={whole.data ?? log.data?.text ?? ""}
      cut={cut}
      running={false}
      empty={log.isPending ? LOADING : log.error ? null : "This file is no longer on disk."}
      actions={
        <>
          {cut ? (
            <button
              type="button"
              disabled={whole.isFetching}
              className="shrink-0 text-xs font-semibold text-accent"
              onClick={() => void whole.refetch()}
            >
              {whole.isFetching ? "loading…" : "Show the whole log"}
            </button>
          ) : null}
          <DownloadTrace trialId={trialId} name={name} label="download" taskLog />
        </>
      }
      onText={onText}
    >
      {cut ? <p className="px-3 py-2 text-xs text-muted">Showing the last 4 MiB. Download for the complete file.</p> : null}
      {failed?.error ? <LogError error={failed.error} onRetry={() => void failed.refetch()} /> : null}
    </LogText>
  );
}

/** A log as its stream brings it. */
function StreamedLog({ reference, devUserId, running, cancel, onText, onEmpty, onLost }: LogOfProps) {
  const { steps, error, isPending, transcript } = useLiveTranscript(reference, devUserId);
  // The request a stream opens on and the grader's output are not the log's.
  const text = useMemo(
    () => (steps ?? []).map((step) => step.source === "agent" ? step.message ?? "" : "").join(""),
    [steps],
  );
  /** Why the live text stops short: too long to stream on, or the connection is gone. */
  const notice = transcript?.steps.find((step) => step.id === "notice:degraded" || step.id === "notice:disconnected");
  const lost = Boolean(error) || Boolean(transcript?.steps.some((step) => step.id === "notice:disconnected"));
  useEffect(() => { if (lost) onLost(reference); }, [lost, onLost, reference]);
  // Only a stream that brought its run's end says that the log has no line.
  const empty = !text && !running && !lost && transcript !== undefined && transcript.status !== "running";
  useEffect(() => { if (empty) onEmpty?.(); }, [empty, onEmpty]);
  return (
    <LogText
      text={text}
      running={running}
      empty={error ? null : isPending ? LOADING : running ? "Waiting for the first lines." : "This run streamed no log."}
      actions={cancel}
      onText={onText}
    >
      {error ? <p role="alert" className="px-3 py-2 text-xs text-err">Could not load the live log: {error.message}</p> : null}
      {notice?.kind === "setup" ? <p role="status" className="px-3 py-2 text-xs text-warn">{notice.detail}</p> : null}
    </LogText>
  );
}

/** A log's text in a scrolling box, with a button for each source it names. */
function LogText({ text, cut = false, running, empty, actions, onText, children }: {
  text: string;
  /** The text is a log's last part; once all of it is here, the box opens at its first line. */
  cut?: boolean;
  running: boolean;
  /** What stands in place of the lines while there are none. */
  empty: string | null;
  actions?: ReactNode;
  onText?: () => void;
  /** Why the text stops short, or could not be read. */
  children?: ReactNode;
}) {
  const [only, setOnly] = useState<string | null>(null);
  const entries = useMemo(() => logEntries(text), [text]);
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
  useLayoutEffect(() => {
    if (!openedLive.current && box.current) box.current.scrollTop = 0;
  }, [cut]);
  useEffect(/** Stay on the end when the box gets shorter, as when the row above it grows at run end. */ () => {
    return stayAtEnd(box.current, /** Whether the reader still follows. */ () => follow.current, lastTop);
  }, []);

  return (
    <section aria-label={running ? "Live log" : "Combined log"} className="flex h-full min-h-0 flex-col">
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
        {actions}
      </div>
      {children}
      {hasText || empty === null ? null : <p role="status" className="px-3 py-2 text-xs text-muted">{empty}</p>}
      <div
        ref={box}
        data-testid="live-log-text"
        className="min-h-0 flex-1 overflow-y-auto whitespace-pre-wrap break-words px-3 py-2 font-mono text-[11.5px] leading-relaxed"
        onScroll={/** Keep or drop following. */ ({ currentTarget }) => {
          follow.current = openedLive.current && followsAfterScroll(currentTarget, follow.current, lastTop);
        }}
      >
        {blocks.map((text, index) => <LogBlock key={index} text={text} atEnd={index >= blocks.length - 2} />)}
      </div>
    </section>
  );
}
