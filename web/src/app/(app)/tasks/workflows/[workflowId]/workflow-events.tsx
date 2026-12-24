"use client";

import { useInfiniteQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";

import { counted, Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import { type EventSearch, fetchWorkflowEvents, refinementKeys, type WorkflowEvent } from "@/data/refinement-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { cn, formatViewerTimestamp } from "@/lib/utils";

import { workflowRoundHref, workflowRunHref } from "../workflow-addresses";

const EVERY_EVENT: EventSearch = { run: "", outcome: "", from: "", to: "" };

/** What the log can be searched by as an outcome: the read's word and the page's. */
const OUTCOMES = [
  ["", "Any outcome"],
  ["not_delivered", "Not delivered"],
  ["refused", "Refused"],
  ["started", "Started"],
  ["waiting", "Waiting"],
  ["waiting_for_group", "Waiting for the master plan"],
  ["workflow_off", "Workflow off"],
  ["failed", "Failed"],
] as const;

/** The colors of the outcomes that are good or bad; any other is muted. */
const OUTCOME_COLORS: Readonly<Record<string, string>> = { started: "text-ok", refused: "text-err", failed: "text-err" };

/** A workflow's event log: each ended run's event, what came of it and whether the service got it. */
export function WorkflowEvents({ workflowId, userId }: { workflowId: string; userId: string }) {
  const [search, setSearch] = useState(EVERY_EVENT);
  const key = refinementKeys.events(userId, workflowId);
  const list = useInfiniteQuery({
    queryKey: [...key, search],
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) => fetchWorkflowEvents(workflowId, search, pageParam, signal),
    getNextPageParam: (page) => page.next ?? undefined,
  });
  // A run deleted takes its event with it, which only the folder's notice tells of.
  useLiveSubjects([liveSubject.refinement(workflowId), liveSubject.traceFolder(workflowId)], key);
  const retry = () => void list.refetch();
  const pages = list.data?.pages ?? [];
  const rows = pages.flatMap((page) => page.events.map((event) => ({ event, asked: page.results === "ok" })));
  // Only the service knows an outcome, so without it a search by one has no answer at all.
  const cannotSearch =
    search.outcome !== "" && list.error instanceof DatasetRequestError && list.error.status === 503;
  return (
    <>
      <Filters search={search} onSearch={(over) => setSearch((current) => ({ ...current, ...over }))} />
      {pages.some((page) => page.results === "unavailable") ? <Failure text={UNAVAILABLE} onRetry={retry} /> : null}
      {!list.data ? (
        list.isError ? (
          <Failure
            text={cannotSearch ? "Can't search by this outcome right now." : "Could not load the event log."}
            onRetry={retry}
          />
        ) : (
          <p role="status" className="font-mono text-[11px] text-faint">Loading events…</p>
        )
      ) : (
        <>
          {list.isError && !list.isFetchNextPageError ? (
            <Failure text="Could not refresh the event log." onRetry={retry} />
          ) : null}
          {rows.length > 0 ? (
            <ul aria-label="Events" className="surface-card divide-y divide-border-soft px-4">
              {rows.map(({ event, asked }) => (
                <EventRow key={event.id} workflowId={workflowId} event={event} asked={asked} />
              ))}
            </ul>
          ) : Object.values(search).some(Boolean) ? (
            <p className="font-mono text-[11px] text-faint">No events match.</p>
          ) : (
            // Review note: the empty log's sentence and a row's two "no result" sentences are states asked for and
            // approved, not notes about figures (UI rule 2): "nobody could ask" and "no record" must read apart.
            <p className="font-mono text-[11px] text-faint">No end events yet. Your workflow&apos;s run-ended request sends one.</p>
          )}
          {/* Retry reads the list again from the top, so a page never asks after an event that is gone. */}
          {list.isFetchNextPageError ? <Failure text="Could not load more events." onRetry={retry} /> : null}
          {list.hasNextPage ? (
            <button type="button" className="button-secondary" disabled={list.isFetchingNextPage} onClick={() => void list.fetchNextPage()}>
              Show more
            </button>
          ) : null}
        </>
      )}
    </>
  );
}

/** The search fields. A name searches on Enter or on leaving its box, the others as they are picked. */
function Filters({ search, onSearch }: { search: EventSearch; onSearch: (over: Partial<EventSearch>) => void }) {
  const [name, setName] = useState(search.run);
  const commit = () => {
    const run = name.trim();
    setName(run);
    onSearch({ run });
  };
  const field = "grid min-w-0 gap-1";
  const caption = "font-mono text-[10.5px] text-faint";
  return (
    <div role="search" aria-label="Events" className="grid grid-cols-2 gap-2 sm:grid-cols-[2fr_1.5fr_1fr_1fr]">
      <label className={cn(field, "col-span-2 sm:col-span-1")}>
        <span className={caption}>Run</span>
        <input
          className="input w-full text-[12px]"
          placeholder="Lane or run name"
          value={name}
          onChange={(event) => setName(event.target.value)}
          onBlur={commit}
          onKeyDown={(event) => {
            if (event.key === "Enter") commit();
          }}
        />
      </label>
      <label className={cn(field, "col-span-2 sm:col-span-1")}>
        <span className={caption}>Outcome</span>
        <select className="input w-full text-[12px]" value={search.outcome} onChange={(event) => onSearch({ outcome: event.target.value })}>
          {OUTCOMES.map(([value, words]) => <option key={value} value={value}>{words}</option>)}
        </select>
      </label>
      {(["from", "to"] as const).map((end) => (
        <label key={end} className={field}>
          <span className={caption}>{end === "from" ? "From" : "To"}</span>
          <input
            type="date"
            className="input w-full min-w-0 text-[12px]"
            value={search[end]}
            onChange={(event) => onSearch({ [end]: event.target.value })}
          />
        </label>
      ))}
    </div>
  );
}

/** One event: when and which run, what came of it, then where its delivery stands. */
function EventRow({ workflowId, event, asked }: {
  workflowId: string;
  event: WorkflowEvent;
  /** Whether the service answered for this page, so no result means that it has no record. */
  asked: boolean;
}) {
  const { run, delivery, result } = event;
  const { state, attempts, problem } = delivery;
  // The service can hold only an event that was tried: not one never sent, nor one it refused.
  const tried = state === "retrying" || state === "delivered";
  const next = delivery.next_attempt_at ? `, next ${formatViewerTimestamp(delivery.next_attempt_at)}` : "";
  return (
    // Review note: a run has one end event (`run_id` is unique), and the list sharing the search's name is no
    // landmark, so neither name is heard twice where a reader picks by it.
    <li aria-label={run.name} className="space-y-0.5 py-2.5 text-[11.5px]">
      <p className="flex flex-wrap items-center gap-2">
        <span className="font-mono text-[10.5px] text-faint">{formatViewerTimestamp(event.at)}</span>
        <span className="min-w-0 break-words font-mono text-[10.5px] text-muted">{run.lane}</span>
        <Link className="min-w-0 break-words text-[12.5px] font-medium" href={workflowRunHref(workflowId, run.id)}>
          {run.name}
        </Link>
      </p>
      {result ? (
        <p className={OUTCOME_COLORS[result.outcome] ?? "text-muted"}>
          {result.round === null ? (
            result.summary
          ) : (
            <Link className="underline underline-offset-2" href={workflowRoundHref(workflowId, result.round)}>
              {result.summary}
            </Link>
          )}
        </p>
      ) : null}
      {state === "waiting" ? <p className="text-muted">Waiting to be sent.</p> : null}
      {state === "retrying" ? <p className="text-err">{`Not delivered yet. Tried ${counted(attempts, "time")}${next}.`}</p> : null}
      {problem ? <p className="text-err">{problem}</p> : null}
      {delivery.delivered_at && attempts > 1 ? (
        <p className="text-faint">{`Delivered at ${formatViewerTimestamp(delivery.delivered_at)} after ${attempts} tries.`}</p>
      ) : null}
      {!result && tried && !asked ? <p className="text-muted">What it started isn&apos;t known right now.</p> : null}
      {!result && state === "delivered" && asked ? <p className="text-muted">Delivered. Refinement has no record of it.</p> : null}
    </li>
  );
}
