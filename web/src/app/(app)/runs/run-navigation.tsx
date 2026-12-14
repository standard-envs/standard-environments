"use client";

import { useRouter } from "next/navigation";
import { createContext, useContext, useLayoutEffect, useMemo, useRef, useState, type MouseEvent, type ReactNode } from "react";

import { RowLink } from "@/components/ui/row-link";
import { ApiRequestError, fetchJob, resolveLaunchTaskId } from "@/data/client";
import type { Run } from "@/data/runs-client";
import { useIdentity } from "@/lib/identity";
import { useZeroListChange } from "@/lib/zero-reads";

import { taskJobHref, type RunDestination } from "./run-link";

type Workbench = Exclude<RunDestination, string>;
type Intent = { scope: object; runId: string; destination: Workbench };
type Notice = { intent: Intent; text: string };

/** Share the latest selection and row feedback between the table and activity. */
function useIntent() {
  return { latestRef: useRef<Intent | null>(null), feedback: useState<Notice | null>(null) };
}

const RunIntents = createContext<ReturnType<typeof useIntent> | null>(null);

/** Coordinate activations on the two lists. */
export function RunNavigationProvider({ children }: { children: ReactNode }) {
  return <RunIntents.Provider value={useIntent()}>{children}</RunIntents.Provider>;
}

/** Resolve just the deliberately selected task or job under the current identity. */
async function workbenchHref(destination: Workbench): Promise<string | null> {
  if (destination.jobId === undefined) {
    const task = await resolveLaunchTaskId(destination.taskId);
    return task === destination.taskId ? `/tasks/${task}` : null;
  }
  const job = await fetchJob(destination.jobId, { includeNavigationTask: true });
  const task = job.navigationTaskId;
  return job.id === destination.jobId && task && task === job.taskId
    && (destination.taskId === undefined || task === destination.taskId)
    ? taskJobHref(job.id, task) : null;
}

/** Accept the latest response only while its viewer and displayed window are current. */
export function useRunNavigation(viewer: string, scope: string, rows?: readonly Run[]) {
  const router = useRouter();
  const { identity } = useIdentity();
  const generation = useZeroListChange();
  const shared = useContext(RunIntents);
  const local = useIntent();
  const { latestRef, feedback: [notice, setNotice] } = shared ?? local;
  const candidates = JSON.stringify(rows?.map((row) => [
    row.jobId, row.taskId, row.submittedBy, row.status, row.cancelRequestedAt,
    row.retryOfJobId, row.replacedByJobId, row.trialIds[0],
  ]));
  const selectionScope = useMemo(() => ({ viewer, identity, generation, scope, candidates }), [viewer, identity, generation, scope, candidates]);
  useLayoutEffect(() => () => {
    if (latestRef.current?.scope === selectionScope) latestRef.current = null;
  }, [latestRef, selectionScope]);

  /** Discard the pending selection before another action proceeds. */
  function clear() {
    latestRef.current = null;
    setNotice(null);
  }

  /** Start one owning read and leave earlier selections behind. */
  async function open(runId: string, destination: RunDestination | null) {
    if (destination === null || typeof destination === "string") {
      clear();
      if (destination) router.push(destination);
      return;
    }
    const current = latestRef.current;
    if (current?.scope === selectionScope && current.runId === runId
      && current.destination.jobId === destination.jobId && current.destination.taskId === destination.taskId) return;
    const intent = { scope: selectionScope, runId, destination };
    latestRef.current = intent;
    setNotice({ intent, text: "Checking task access…" });
    let href: string | null = null;
    let text = "This task is unavailable.";
    try {
      href = await workbenchHref(destination);
    } catch (error) {
      if (!(error instanceof ApiRequestError && error.status === 404)) text = "Could not check task access. Try again.";
    }
    if (latestRef.current !== intent) return;
    latestRef.current = null;
    setNotice(href ? null : { intent, text });
    if (href) router.push(href);
  }

  /** Supersede a pending workbench read before an ordinary trial link starts navigation. */
  function followTrial(event: MouseEvent<HTMLElement>) {
    if (event.target instanceof Element && event.target.closest('a[href^="/trials/"]')) clear();
  }

  return { open, followTrial, notice: notice?.intent.scope === selectionScope ? notice : null };
}

/** Keep trial links and use a button for access checks, with no speculative href. */
export function RunDestinationControl({ destination, onOpen, children, className, title }: {
  destination: RunDestination;
  onOpen: (destination: RunDestination | null) => void;
  children: ReactNode;
  className?: string;
  title?: string;
}) {
  if (typeof destination === "string") return (
    <RowLink href={destination} className={className} title={title} onClick={(event) => event.stopPropagation()}>{children}</RowLink>
  );
  return (
    <button type="button" className={className} title={title} onClick={(event) => {
      event.stopPropagation();
      onOpen(destination);
    }}>{children}</button>
  );
}
