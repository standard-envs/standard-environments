"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useId, useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { REFINEMENTS_PLAN_SOURCE, workflowRoundHref } from "@/app/(app)/tasks/workflows/workflow-addresses";
import { DatasetRequestError } from "@/data/dataset-client";
import { fetchRefinementCards, refinementCardsKey, type RefinementCard } from "@/data/refinement-cards-client";
import { fetchTraceFolders, traceKeys, type TraceFolder } from "@/data/traces-client";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveEvents, useLiveSubjects } from "@/lib/live-events";
import { useMarkContent } from "@/lib/page-reads";
import { formatViewerDate, formatViewerTime } from "@/lib/utils";

import { BatchChip, RoundChip, RoundSteps } from "./workflow-round";
import { counted } from "./workflow-refinement";
import { RefinementAvailability } from "./refinement-availability";

/** Keep each viewer's mounted list and live revision together. */
export function Refinements() {
  const { identity } = useIdentity();
  return (
    <div data-docs-target="tasks-refinements" tabIndex={-1}>
      <RefinementAvailability userId={identity.userId}>
        <RefinementList key={identity.userId} viewer={identity.userId} />
      </RefinementAvailability>
    </div>
  );
}

/** Read one signed list and refresh it on scope changes or a readable workflow's notices. */
function RefinementList({ viewer }: { viewer: string }) {
  const live = useLiveEvents();
  const visibility = liveSubject.traceFolders(viewer);
  const [visibilityRevision, setVisibilityRevision] = useState(() => live?.heardRevision(visibility ?? "") ?? 0);
  const foldersKey = traceKeys.folders(viewer);
  const cardsKey = refinementCardsKey(viewer);
  const folders = useQuery({
    queryKey: foldersKey,
    queryFn: ({ signal }) => fetchTraceFolders(signal),
    refetchOnMount: "always",
  });
  const scoped = folders.isSuccess && folders.isFetchedAfterMount;
  const cards = useQuery({
    queryKey: cardsKey,
    queryFn: async ({ signal }) => {
      const revision = live?.heardRevision(visibility ?? "") ?? 0;
      return { revision, rows: await fetchRefinementCards(signal) };
    },
    enabled: scoped,
    refetchOnMount: "always",
    retry: false,
    staleTime: 0,
  });
  useEffect(() => {
    if (!live || !visibility) return;
    return live.add([visibility], /** Hide any read that started before this visibility change. */ () => {
      setVisibilityRevision(live.heardRevision(visibility));
    }, undefined, false);
  }, [live, visibility]);
  useLiveSubjects([visibility], foldersKey);
  useLiveSubjects([visibility, liveSubject.refinementCards(viewer)], cardsKey);

  const error = folders.error ?? cards.error;
  const current = scoped && !folders.isFetching && cards.isFetchedAfterMount && cards.data?.revision === visibilityRevision;
  const byWorkflow = new Map(folders.data?.map((folder) => [folder.folder_id, folder]));
  const emptyNotice = byWorkflow.size ? "No saved refinements yet." : "No workflows available.";
  const visible = current && cards.data ? cards.data.rows.flatMap((card) => {
    const folder = byWorkflow.get(card.workflowId);
    return folder ? [{ card, folder }] : [];
  }) : [];
  const showList = !error && current && visible.length > 0;
  useMarkContent(Boolean(error) || current);

  return (
    <section aria-label="Refinements" className="surface-card mb-4 overflow-hidden">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 border-b border-border-soft bg-elev/65 px-4 py-2.5">
        <span className="section-label">Refinements</span>
        {showList && <span className="text-[11px] text-muted">{`${counted(visible.length, "refinement")}, newest first.`}</span>}
      </div>
      {error ? (
        <ListNotice error={error} retry={() => {
          if (folders.error) void folders.refetch({ cancelRefetch: false });
          else void cards.refetch({ cancelRefetch: false });
        }} />
      ) : showList ? (
        <ul aria-label="Saved refinement cards" className="divide-y divide-border-soft">
          {visible.map(({ card, folder }) => (
            // The service groups a workflow's builds by saved run, or by tree when there is no run.
            <li key={JSON.stringify([card.workflowId, card.workRun, card.workRun === null ? card.tree : null])}>
              <SavedRefinement card={card} folder={folder} owned={folder.owner_id === viewer} />
            </li>
          ))}
        </ul>
      ) : (
        <p role="status" className="p-4 text-[12.5px] text-muted">
          {current ? emptyNotice : "Loading refinements…"}
        </p>
      )}
    </section>
  );
}

/** Show a refused or failed read in place of its results. */
function ListNotice({ error, retry }: { error: Error; retry: () => void }) {
  const status = error instanceof DatasetRequestError ? error.status : undefined;
  if (status === 401 || status === 403) {
    return <p role="alert" className="p-4 text-[12.5px] text-err">You don’t have access to refinements.</p>;
  }
  return (
    <div role="alert" className="flex items-center gap-3 p-4 text-[12.5px] text-err">
      Could not read refinements.
      <button type="button" className="button-secondary" onClick={retry}>Retry</button>
    </div>
  );
}

/** One plan's link and status chip, named for the selected plan. */
function PlanLink({ card, round }: { card: RefinementCard; round: RefinementCard["rounds"][number] }) {
  return (
    <li className="flex flex-wrap items-center gap-2 text-[11.5px]">
      <Link
        className="text-accent underline underline-offset-2"
        href={workflowRoundHref(card.workflowId, round.id, REFINEMENTS_PLAN_SOURCE)}
        prefetch={false}
      >
        {round.id === card.selected.id ? "Open selected plan" : `Open plan ${round.id}`}
      </Link>
      <RoundChip status={round.status} />
      <BatchChip launch={round} />
    </li>
  );
}

/** The selected plan stays visible; its stages and the other plans fold behind their count. */
function PlanList({ card }: { card: RefinementCard }) {
  const moreId = useId();
  return (
    <div className="space-y-1">
      <ol aria-label="Selected plan">
        <PlanLink card={card} round={card.selected} />
      </ol>
      <details className="space-y-1">
        <summary id={moreId} className="cursor-pointer text-[11px] text-muted">
          {counted(card.rounds.length, "plan")}
        </summary>
        <div role="group" aria-labelledby={moreId} className="space-y-1">
          <RoundSteps stages={card.selected.stages} />
          {card.rounds.some((round) => round.id !== card.selected.id) && (
            <ol aria-label="Other plans" className="space-y-1">
              {card.rounds.filter((round) => round.id !== card.selected.id).map((round) => (
                <PlanLink key={round.id} card={card} round={round} />
              ))}
            </ol>
          )}
        </div>
      </details>
    </div>
  );
}

/** Show the supplied card and the plans for its builds in service order. */
function SavedRefinement({ card, folder, owned }: { card: RefinementCard; folder: TraceFolder; owned: boolean }) {
  const identity = card.workRun ? `Run ${card.workRun}` : `Session ${card.tree}`;
  return (
    <article aria-label={card.title ?? identity} className="space-y-2 px-4 py-3">
      {card.title && <h2 className="break-words text-sm font-semibold text-text">{card.title}</h2>}
      <p className="flex flex-wrap gap-x-3 gap-y-0.5 break-all text-[11px] text-muted">
        <span>{folder.name}</span>
        <span>{identity}</span>
        {card.workRun && <span>Session {card.tree}</span>}
        {card.createdAt && <span>Started <CardTime value={card.createdAt} /></span>}
        {owned && card.formSavedAt && <span>Form saved <CardTime value={card.formSavedAt} /></span>}
        {owned && card.agentSession && <span>Agent session {card.agentSession.cli} · {card.agentSession.id}</span>}
      </p>
      {card.goal && (
        <p className="whitespace-pre-wrap break-words text-[12.5px] text-text">
          <span className="font-medium text-muted">Goal:</span> {card.goal}
        </p>
      )}
      {card.selected.failure && <p className="break-words text-[11.5px] text-err"><CreditRefusalText text={card.selected.failure} /></p>}
      <PlanList card={card} />
    </article>
  );
}

/** Show a saved timestamp in the viewer's local time. */
function CardTime({ value }: { value: string }) {
  return <time dateTime={value}>{formatViewerDate(value)} {formatViewerTime(value)}</time>;
}
