"use client";

import { useInfiniteQuery } from "@tanstack/react-query";
import Link from "next/link";
import type { ReactNode } from "react";

import { Chip, type ChipProps } from "@/components/ui/chip";
import { RefinementAvailability } from "@/components/refinement-availability";
import { Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import { fetchEvals, type RefinementEval, refinementKeys } from "@/data/refinement-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { formatRelative } from "@/lib/utils";

/** What an eval's status reads as; a status added later reads as its own word. */
const EVAL_WORDS: Readonly<Record<string, readonly [string, ChipProps["tone"]]>> = {
  queued: ["Starting", "accent"],
  running: ["Running", "accent"],
  passed: ["Passed", "ok"],
  held: ["Held for you", "warn"],
  done: ["Done", "ok"],
  failed: ["Failed", "err"],
  cancelled: ["Cancelled", "neutral"],
};

const TYPE_WORDS: Readonly<Record<string, string>> = { single: "single agent", mac: "team" };

/** A code or status the pages have no words of their own for, as words. */
export function plain(code: string): string {
  return code.replaceAll("_", " ");
}

/** Whether an eval has not ended, as far as its status says. */
export function isGoing(record: RefinementEval): boolean {
  return record.status === "queued" || record.status === "running";
}

/** The words and color of an eval's chip. */
function chipOf(record: RefinementEval): readonly [string, ChipProps["tone"]] {
  if (record.cancelAsked && isGoing(record)) return ["Cancelling", "warn"];
  const waiting = record.stages.length > 0 && record.stages.every((each) => each.state === "pending");
  if (record.status === "running" && waiting) return EVAL_WORDS.queued;
  if (record.status === "done" && record.mapOnly) return ["Mapped", "ok"];
  return EVAL_WORDS[record.status] ?? [plain(record.status), "neutral"];
}

/** How an eval stands, as a chip. */
export function EvalChip({ record }: { record: RefinementEval }) {
  const [words, tone] = chipOf(record);
  return <Chip tone={tone}>{words}</Chip>;
}

/** The kind of eval, builder CLI, and model that builds it. */
export function builderWords(record: RefinementEval): string[] {
  const kind = record.type === null ? "" : (TYPE_WORDS[record.type] ?? record.type);
  return [kind, record.builderCli, record.model].filter((word): word is string => Boolean(word));
}

/** Where one eval's page is. */
export function evalHref(evalId: string): string {
  return `/tasks/evals/${encodeURIComponent(evalId)}`;
}

/** The Evals section waits for service configuration before reading the caller's evals. */
export function EvalsList({ userId }: { userId: string }) {
  return (
    <section aria-label="Evals" data-docs-target="tasks-evals" tabIndex={-1} className="grid min-h-0 content-start gap-3">
      <RefinementAvailability userId={userId}><ConfiguredEvalsList userId={userId} /></RefinementAvailability>
    </section>
  );
}

/** Read and follow the caller's evals once refinement is configured. */
function ConfiguredEvalsList({ userId }: { userId: string }) {
  const key = refinementKeys.evals(userId);
  const list = useInfiniteQuery({
    queryKey: key,
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) => fetchEvals(pageParam, signal),
    getNextPageParam: (page) => page.next ?? undefined,
  });
  useLiveSubjects([liveSubject.refinementEvals(userId)], key);
  useMarkContent(queryView(list, { keepsData: true }) === "content");
  const retry = () => void list.refetch();
  const evals = list.data?.pages.flatMap((page) => page.evals) ?? [];
  const status = list.error instanceof DatasetRequestError ? list.error.status : undefined;
  let content: ReactNode = null;
  if (!list.data && list.isError) {
    content = <Failure text={status === 503 ? UNAVAILABLE : "Could not load your evals."} onRetry={retry} />;
  } else if (list.data) {
    content = (
      <>
        {list.isError && !list.isFetchNextPageError ? (
          <Failure text="Could not refresh your evals." onRetry={retry} />
        ) : null}
        {evals.length > 0 ? (
          <ul aria-label="Evals" className="surface-card divide-y divide-border-soft px-4">
            {evals.map((record) => (
              <EvalRow key={record.id} record={record} />
            ))}
          </ul>
        ) : (
          <p className="font-mono text-[11px] text-faint">No evals yet.</p>
        )}
        {/* Retry reads the list again from the top, so a page never asks after an eval that is gone. */}
        {list.isFetchNextPageError ? <Failure text="Could not load more evals." onRetry={retry} /> : null}
        {list.hasNextPage ? (
          <button
            type="button"
            className="button-secondary justify-self-start"
            disabled={list.isFetchingNextPage}
            onClick={() => void list.fetchNextPage()}
          >
            Show more
          </button>
        ) : null}
      </>
    );
  }
  return content;
}

/** One eval's line, which opens its page. */
function EvalRow({ record }: { record: RefinementEval }) {
  const about = [
    ...builderWords(record),
    record.round ? `from ${record.round}` : "",
    record.createdAt === null ? "" : formatRelative(record.createdAt),
  ];
  return (
    <li>
      <Link href={evalHref(record.id)} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-2.5 hover:text-accent">
        <span className="min-w-0 break-words text-[13px] font-medium">{record.label}</span>
        <EvalChip record={record} />
        <span className="min-w-0 break-words font-mono text-[10.5px] text-faint sm:ml-auto">{about.filter(Boolean).join(" · ")}</span>
      </Link>
    </li>
  );
}
