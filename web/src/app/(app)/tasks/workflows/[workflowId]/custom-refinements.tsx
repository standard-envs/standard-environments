"use client";

import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { type ReactNode, useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { MachineCost } from "@/components/machine-cost";
import { RefinementLogs } from "@/components/refinement-logs";
import { Chip } from "@/components/ui/chip";
import { counted, Failure, useSwitchedOn } from "@/components/workflow-refinement";
import { BatchChip, reasonText, repositoryRefusal, RoundChip } from "@/components/workflow-round";
import { DatasetRequestError } from "@/data/dataset-client";
import { type CustomRefinement, fetchCustomRefinements, refinementKeys, startCustomRefinement } from "@/data/refinement-client";
import { repositoryForLane, type TraceFolderDetail } from "@/data/traces-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { formatRelative } from "@/lib/utils";

import { workflowRefineHref, workflowRoundHref, workflowSettingsHref } from "../workflow-addresses";
import { restoreDraft, storeDraft, untouched } from "./refine/refine-draft";
import { pressFailure } from "./workflow-run-actions";

interface Place {
  readonly workflowId: string;
  readonly userId: string;
  readonly owned: boolean;
  readonly refinement: TraceFolderDetail["refinement"];
}

/** The refinements a person asked for in one workflow, newest first. */
export function CustomRefinements(place: Place) {
  const { workflowId, userId, owned } = place;
  const starts = useSwitchedOn("workflow-refinement", owned) === true;
  const key = refinementKeys.custom(userId, workflowId);
  const list = useQuery({ queryKey: key, queryFn: /** Read the ones on show. */ ({ signal }) => fetchCustomRefinements(workflowId, undefined, signal) });
  useLiveSubjects([liveSubject.refinement(workflowId)], key);
  const [opened, setOpened] = useState(false);
  const shown = list.data?.rows ?? [];
  // The older ones are read only once asked for, a page at a time, from before the newest:
  // the service leaves those going or waiting out of these pages, so none is skipped.
  const newest = shown[0]?.id;
  const older = useInfiniteQuery({
    queryKey: [...key, "earlier", newest],
    enabled: opened && newest !== undefined,
    initialPageParam: newest,
    queryFn: /** Read the older ones from before *pageParam*. */ ({ pageParam, signal }) => fetchCustomRefinements(workflowId, pageParam, signal),
    getNextPageParam: /** The next page starts before the last one shown. */ (page) => (page.earlier > 0 ? page.rows.at(-1)?.id : undefined),
  });
  const rest = (older.data?.pages.flatMap((page) => page.rows) ?? []).filter((row) => !shown.some((each) => each.id === row.id));
  const earlier = list.data?.earlier ?? 0;

  if (!list.isError && list.data && shown.length === 0 && earlier === 0) return null;

  const visibleRows = [...shown, ...(opened ? rest : [])];
  const hasTryAgain = starts && visibleRows.some((row) => Boolean(row.tryAgain));
  let listContent: ReactNode = null;
  if (!list.data && !list.isError) {
    listContent = <p className="font-mono text-[11px] text-faint">Loading refinements…</p>;
  } else if (list.data && visibleRows.length > 0) {
    listContent = (
      <ul aria-label="Refinements" className="divide-y divide-border-soft">
        {visibleRows.map((row) => (
          <Row key={row.id} row={row} starts={starts} {...place} />
        ))}
      </ul>
    );
  }

  return (
    <section aria-label="Custom refinements" className="surface-card overflow-hidden">
      <div className="flex flex-wrap items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
        <h2 className="font-mono text-[11.5px] font-medium">Custom refinements</h2>
      </div>
      <div className="space-y-2 px-4 py-2">
        {list.isError ? (
          <Failure text={list.data ? "Could not refresh refinements." : "Could not load refinements."} onRetry={/** Read the list again. */ () => void list.refetch()} />
        ) : null}
        {listContent}
        {earlier > 0 ? (
          <div className="flex flex-wrap items-center gap-2">
            <button type="button" className="button-secondary" aria-expanded={opened} onClick={/** Show or hide the older ones. */ () => setOpened(!opened)}>
              {counted(earlier, "earlier refinement")}
            </button>
            {opened && older.isFetching ? <p className="font-mono text-[11px] text-faint">Loading refinements…</p> : null}
            {opened && older.isError ? <Failure text="Could not load earlier refinements." onRetry={/** Read the older ones again. */ () => void older.refetch()} /> : null}
            {opened && older.hasNextPage ? (
              <button type="button" className="button-secondary" disabled={older.isFetchingNextPage} onClick={/** Read the next page of older ones. */ () => void older.fetchNextPage()}>
                Show more
              </button>
            ) : null}
          </div>
        ) : null}
        {hasTryAgain ? <MachineCost what="Starting a refinement" /> : null}
      </div>
    </section>
  );
}

/** A round's status once it has one, else how far asking for it got. */
function Status({ row }: { row: CustomRefinement }) {
  if (row.roundStatus) return <RoundChip status={row.roundStatus} />;
  if (row.status === "starting") return <Chip tone="accent">Starting</Chip>;
  if (row.status === "not_started") return <Chip tone="warn">Not started yet</Chip>;
  // Review note: the service sends the round of every "started" row in the same answer,
  // so this last line only satisfies the type.
  return <Chip>{row.status}</Chip>;
}

/** What was typed, under the names the form gives it. */
const TYPED = [["wrong", "What went wrong"], ["goal", "Goal"], ["notes", "Notes"]] as const;

const REPLACE = "Start again replaces what you typed in the form. Continue?";
const COPY_FAILED = "Could not save the new draft in this tab.";

/** One refinement: how it stands, what was asked, and what can be done with it. */
function Row({ row, starts, workflowId, userId, owned, refinement }: Place & {
  row: CustomRefinement;
  /** Whether the reader may start another. */
  starts: boolean;
}) {
  const router = useRouter();
  const [copyFailed, setCopyFailed] = useState(false);
  const number = row.pullRequest?.split("/").at(-1);
  const linked = Boolean(repositoryForLane(refinement, row.lane));
  /** Open the form filled from this row: a new refinement, under an id of its own. */
  function again(onReset?: () => void) {
    const run = { lane: row.lane, folder: row.run, name: row.runName };
    const kept = restoreDraft(userId, workflowId);
    // Review note: a picked run is replaced without asking, as this button picks this row's run.
    if (TYPED.some(([field]) => kept[field] && kept[field] !== row[field]) && !window.confirm(REPLACE)) return;
    if (!storeDraft(userId, workflowId, { ...untouched(), run, wrong: row.wrong, goal: row.goal, notes: row.notes })) {
      setCopyFailed(true);
      return;
    }
    setCopyFailed(false);
    onReset?.();
    router.push(workflowRefineHref(workflowId));
  }
  return (
    <li className="space-y-1 py-2.5">
      <p className="flex flex-wrap items-center gap-2">
        <Status row={row} />
        <BatchChip launch={row} />
        <span className="min-w-0 break-words text-[13px] font-medium">{(row.wrong.trim() || row.goal.trim()).split("\n")[0]}</span>
      </p>
      <p className="font-mono text-[10.5px] text-faint">
        {row.runName} · {row.lane} · {formatRelative(row.requestedAt)}
      </p>
      {row.waiting ? (
        <p className="flex flex-wrap items-center gap-2 text-[11.5px] text-warn">
          <CreditRefusalText text={reasonText(row.waiting, linked)} />
          {row.waiting.lastAttempt ? <span className="font-mono text-[10.5px]">{formatRelative(row.waiting.lastAttempt)}</span> : null}
          {owned && repositoryRefusal(row.waiting) ? (
            <Link className="text-accent underline" href={workflowSettingsHref(workflowId, row.lane)}>Target</Link>
          ) : null}
        </p>
      ) : null}
      <details>
        <summary className="cursor-pointer text-[12px] text-muted">{owned ? "What you asked" : "What was asked"}</summary>
        <dl className="space-y-1 py-1 text-[12px]">
          {TYPED.filter(([field]) => row[field]).map(([field, label]) => (
            <div key={field}>
              <dt className="text-faint">{label}</dt>
              <dd className="whitespace-pre-wrap break-words">{row[field]}</dd>
            </div>
          ))}
        </dl>
      </details>
      <div className="flex flex-wrap items-center gap-2">
        {row.round ? (
          <Link className="button-secondary" href={workflowRoundHref(workflowId, row.round)}>
            Open plan
          </Link>
        ) : null}
        {starts && row.roundStatus === "plan_failed" ? (
          <button type="button" className="button-secondary" onClick={/** Copy the failed row into a fresh draft. */ () => again()}>
            Start again
          </button>
        ) : null}
        {row.pullRequest ? (
          <a className="text-[12px] underline" href={row.pullRequest} target="_blank" rel="noreferrer">
            Pull request #{number}
          </a>
        ) : null}
      </div>
      {owned ? <RefinementLogs workflowId={workflowId} selector={{ request_id: row.id }} /> : null}
      {starts && row.tryAgain ? <TryAgain row={row} workflowId={workflowId} userId={userId} onStartAgain={again} /> : null}
      {copyFailed ? <p role="alert" className="text-[11.5px] text-err">{COPY_FAILED}</p> : null}
    </li>
  );
}

/** Ask again for a refinement that has not started, under its own id so it starts once. */
function TryAgain({ row, workflowId, userId, onStartAgain }: {
  row: CustomRefinement;
  workflowId: string;
  userId: string;
  onStartAgain: (onReset: () => void) => void;
}) {
  const client = useQueryClient();
  const press = useMutation({
    mutationFn: /** Send the row's own request again. */ () => startCustomRefinement(workflowId, row),
    onSettled: /** Read the list again, whatever came of it. */ () => client.invalidateQueries({ queryKey: refinementKeys.custom(userId, workflowId) }),
  });
  const conflict = press.isError && press.error instanceof DatasetRequestError && press.error.status === 409;
  const showStartAgain = conflict && row.roundStatus !== "plan_failed";
  return (
    <div className="space-y-1">
      <div className="flex flex-wrap items-center gap-2">
        <button type="button" className="button-secondary" disabled={press.isPending || !row.tryAgain?.enabled} onClick={/** Press it. */ () => press.mutate()}>
          {press.isPending ? "Sending…" : row.tryAgain?.label}
        </button>
        {showStartAgain ? (
          <button
            type="button"
            className="button-secondary"
            onClick={/** Start a fresh draft from this row and clear the conflict error. */ () => onStartAgain(() => press.reset())}
          >
            Start again
          </button>
        ) : null}
      </div>
      {press.isError ? <p role="alert" className="text-[11.5px] text-err"><CreditRefusalText text={pressFailure(press.error, "run")} /></p> : null}
    </div>
  );
}
