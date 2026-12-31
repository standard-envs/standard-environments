"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { Fragment, useCallback, useEffect, useMemo, useState, type ReactNode } from "react";

import type { Transcript } from "@/contracts";
import { Chip } from "@/components/ui/chip";
import { WorkflowCrumbs } from "@/components/workflow-crumbs";
import { useZipDownload } from "@/components/workflow-download";
import { EndRun } from "@/components/workflow-runs";
import { DatasetRequestError } from "@/data/dataset-client";
import { trialReviewLayout } from "@/data/layouts";
import { fetchCollectedRunArchive } from "@/data/refinement-sessions-client";
import {
  useWorkflowSessionStream,
  type WorkflowSessionStreamResult,
} from "@/data/use-workflow-session-stream";
import { fetchTraceFolder } from "@/data/traces-client";
import {
  fetchWorkflowRun,
  fetchWorkflowRunArchive,
  safeSourceUrl,
  workflowKeys,
  type WorkflowAgent,
  type WorkflowSession,
} from "@/data/workflow-runs-client";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { useMarkContent } from "@/lib/page-reads";
import {
  formatWorkflowGatewayCost,
  formatWorkflowRunCostParts,
  formatWorkflowRunDuration,
  formatWorkflowRunMetricParts,
} from "@/lib/retained-metrics";
import { formatRelative, formatViewerDate, formatViewerTimestamp } from "@/lib/utils";
import { ModuleHost, type ModuleHostProps } from "@/modules/host";

import { pluginSettingsHref } from "@/app/(app)/settings/settings-sections";
import { tasksSectionHref } from "../../../../tasks-sections";
import { workflowHref, workflowLaneHref } from "../../../workflow-addresses";
import { SessionChainNav, WorkflowRunAgents } from "./workflow-run-agents";

/** Props for the client workflow run view. */
export interface WorkflowRunViewProps {
  readonly workflowId: string;
  readonly runId: string;
  readonly initialSessionId?: string;
  /** Collected of somebody's refinement job: opened from the admins' section, with a download. */
  readonly collected?: boolean;
}

interface SessionRow {
  readonly session: WorkflowSession;
  readonly level: number;
}

/** One workflow run page, keyed by route ids so switching runs resets lane state. */
export function WorkflowRunView({
  workflowId,
  runId,
  initialSessionId,
  collected,
}: WorkflowRunViewProps) {
  return (
    <WorkflowRunBody
      key={`${workflowId}:${runId}`}
      workflowId={workflowId}
      runId={runId}
      initialSessionId={initialSessionId}
      collected={collected}
    />
  );
}

/** Render a plain status line while waiting on the run or an empty lane. */
function StatusLine({ text, className = "p-6" }: { text: string; className?: string }) {
  return (
    <p role="status" className={`font-mono text-[11px] text-faint ${className}`}>
      {text}
    </p>
  );
}

/** Render a run read failure: 404 is final, while other errors offer Retry. */
function RunFailure({
  missing,
  onRetry,
  className,
}: {
  missing: boolean;
  onRetry: () => void;
  className: string;
}) {
  return (
    <p role="alert" className={`flex flex-wrap items-center gap-2 text-sm text-err ${className}`}>
      {missing ? "This workflow run was not found." : "Could not load this workflow run."}
      {missing ? null : (
        <button type="button" className="button-secondary" onClick={onRetry}>
          Retry
        </button>
      )}
    </p>
  );
}

/** Status badge for a workflow run or session (`running` in accent, `ended` in ok). */
function RunStatusChip({ ended }: { ended: boolean }) {
  return <Chip tone={ended ? "ok" : "accent"}>{ended ? "ended" : "running"}</Chip>;
}

/** Heading text for one session lane. */
function sessionLabel(session: WorkflowSession): string {
  if (session.seat) return session.seat;
  return session.parent_session_id || session.parent_cli_session_id ? "Subagent" : "Lead";
}

/** Pick the default lane: newest `last_event_at` among running sessions, else first lead. */
export function pickDefaultSessionId(sessions: readonly WorkflowSession[]): string | null {
  if (sessions.length === 0) return null;
  const running = sessions.filter((session) => session.ended_at === null);
  if (running.length > 0) {
    let best = running[0]!;
    let bestTime = Date.parse(best.last_event_at);
    if (Number.isNaN(bestTime)) bestTime = -Infinity;
    for (let index = 1; index < running.length; index += 1) {
      const candidate = running[index]!;
      const time = Date.parse(candidate.last_event_at);
      if (!Number.isNaN(time) && time > bestTime) {
        best = candidate;
        bestTime = time;
      }
    }
    return best.session_id;
  }
  const firstLead = sessions.find(
    (session) => !session.parent_session_id && !session.parent_cli_session_id,
  );
  return (firstLead ?? sessions[0])!.session_id;
}

/** Order sessions iteratively with subagents under their parent and orphans at top level. */
export function sessionRows(sessions: readonly WorkflowSession[]): SessionRow[] {
  const byId = new Set(sessions.map((session) => session.session_id));
  const childrenByParent = new Map<string, WorkflowSession[]>();
  const roots: WorkflowSession[] = [];
  for (const session of sessions) {
    const parentId = session.parent_session_id;
    if (parentId && parentId !== session.session_id && byId.has(parentId)) {
      const list = childrenByParent.get(parentId) ?? [];
      list.push(session);
      childrenByParent.set(parentId, list);
    } else {
      roots.push(session);
    }
  }
  const rows: SessionRow[] = [];
  const visited = new Set<string>();
  /** Walk a list of roots iteratively with a stack so deep trees cannot overflow. */
  const walk = (initial: readonly WorkflowSession[]) => {
    const stack = initial.map((session) => ({ session, level: 1 })).reverse();
    for (let row = stack.pop(); row; row = stack.pop()) {
      if (visited.has(row.session.session_id)) continue;
      visited.add(row.session.session_id);
      rows.push(row);
      const children = childrenByParent.get(row.session.session_id);
      if (children) {
        for (let index = children.length - 1; index >= 0; index -= 1) {
          stack.push({ session: children[index]!, level: row.level + 1 });
        }
      }
    }
  };
  walk(roots);
  // Any session unreachable from roots (only possible in a cycle) stays visible at top level.
  walk(sessions.filter((session) => !visited.has(session.session_id)));
  return rows;
}

/** Update `?session=` in place without adding a browser history entry. */
function replaceSessionInUrl(sessionId: string): void {
  const url = new URL(window.location.href);
  if (url.searchParams.get("session") === sessionId) return;
  url.searchParams.set("session", sessionId);
  window.history.replaceState(null, "", url.toString());
}

/** Fetch the run, subscribe to `trace_run`, and stream the single selected lane. */
function WorkflowRunBody({
  workflowId,
  runId,
  initialSessionId,
  collected = false,
}: WorkflowRunViewProps) {
  const { identity, capabilities } = useIdentity();
  const key = workflowKeys.run(identity.userId, workflowId, runId);
  const run = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchWorkflowRun(workflowId, runId, signal),
  });
  const folder = useQuery({
    queryKey: ["workflow-owner", identity.userId, workflowId],
    queryFn: ({ signal }) => fetchTraceFolder(workflowId, signal),
    enabled: !collected,
  });
  const owned = folder.data?.owner_id === identity.userId;
  const showDownload = collected || owned;
  const downloadLabel = collected ? "Download" : "Download run (.zip)";
  const download = useZipDownload(run.data?.name || `run-${runId}`, () => {
    if (collected) return fetchCollectedRunArchive(runId);
    return fetchWorkflowRunArchive(workflowId, runId);
  });
  useLiveSubjects(
    [liveSubject.traceRun(runId), owned ? liveSubject.gatewayCalls(identity.userId) : null],
    key,
  );

  const [picked, setPicked] = useState<string | null>(initialSessionId ?? null);
  const sessions = useMemo(() => run.data?.sessions ?? [], [run.data?.sessions]);
  const hasPicked =
    picked !== null && sessions.some((session) => session.session_id === picked);
  const selectedId = hasPicked ? picked : pickDefaultSessionId(sessions);
  // Latch the initial default so later `trace_run` updates never switch lanes mid-read.
  if (!hasPicked && selectedId !== null && selectedId !== picked) {
    setPicked(selectedId);
  }
  const selectedSession = useMemo(
    () => sessions.find((session) => session.session_id === selectedId),
    [selectedId, sessions],
  );

  useEffect(() => {
    if (selectedId) replaceSessionInUrl(selectedId);
  }, [selectedId]);

  const runMissing = run.error instanceof DatasetRequestError && run.error.status === 404;
  const stream = useWorkflowSessionStream(
    workflowId,
    selectedSession,
    Boolean(selectedSession && !runMissing),
  );

  const missing = runMissing || stream.notFound;
  const [transcriptDrawn, setTranscriptDrawn] = useState(false);
  /** Note the transcript module has drawn so the page marks content only after its code paints. */
  const noteTranscriptDrawn = useCallback(() => setTranscriptDrawn(true), []);
  const hasSteps = stream.stepCount > 0 && stream.transcript !== undefined;
  // The lane's content is its first steps, drawn under a stream error too; a state frame alone is not them.
  // Review finding (a zero-count lane marks before its stream) shown invalid: it draws "No steps yet.", not a wait,
  // and a step landing later is a live update.
  useMarkContent(
    !missing && run.data !== undefined &&
    (hasSteps ? transcriptDrawn : (stream.stepCount === 0 && !stream.error && !selectedSession?.step_count)),
  );
  if (missing || (run.isError && !run.data)) {
    return <RunFailure missing={missing} onRetry={() => void run.refetch()} className="p-6" />;
  }
  if (!run.data) return <StatusLine text="Loading workflow run…" />;

  const sourceUrl = safeSourceUrl(run.data.source_url);
  const duration = formatWorkflowRunDuration(run.data);
  const agents = run.data.agents ?? [];
  const effectiveSessions = stream.sessionState
    ? sessions.map((session) =>
        session.session_id === stream.sessionState!.session_id
          ? {
              ...stream.sessionState!,
              parent_session_id:
                session.parent_session_id ?? stream.sessionState!.parent_session_id,
            }
          : session,
      )
    : sessions;
  const rows = sessionRows(effectiveSessions);

  /** Select a session lane and keep its id in the page URL. */
  const handleSelect = (sessionId: string) => {
    setPicked(sessionId);
    replaceSessionInUrl(sessionId);
  };

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-col overflow-y-auto lg:overflow-clip">
      <header className="shrink-0 space-y-1.5 border-b border-border px-4 py-3">
        {collected ? null : (
          <WorkflowCrumbs
            items={[
              { label: "Workflows", href: tasksSectionHref("workflows") },
              { label: folder.data?.name ?? "Workflow", href: workflowHref(workflowId) },
              { label: run.data.lane, href: workflowLaneHref(workflowId, run.data.lane) },
            ]}
          />
        )}
        <div className="flex flex-wrap items-center gap-2">
          {collected ? (
            <Link
              className="button-secondary"
              href={pluginSettingsHref("workflow-refinement")}
            >
              Workflow refinement
            </Link>
          ) : null}
          <h1 className="text-[15px] font-medium">{run.data.name}</h1>
          <RunStatusChip ended={run.data.ended_at !== null} />
          {collected ? <span className="font-mono text-[10.5px] text-muted">{run.data.lane}</span> : null}
          <span className="min-w-0 break-words font-mono text-[10.5px] text-faint">
            {formatViewerDate(run.data.started_at)}
            {" · "}
            {run.data.session_count === 1 ? "1 session" : `${run.data.session_count} sessions`}
            {" · "}
            {run.data.step_count === 1 ? "1 step" : `${run.data.step_count} steps`}
            {run.data.total_tokens !== null
              ? ` · ${run.data.total_tokens.toLocaleString()} tokens`
              : ""}
            {formatWorkflowRunCostParts(run.data).map((part) => ` · ${part}`).join("")}
            {formatWorkflowRunMetricParts(run.data.metrics).map((part) => (
              <Fragment key={part.text}>
                {" · "}
                {part.title !== undefined ? <span title={part.title}>{part.text}</span> : part.text}
              </Fragment>
            ))}
            {duration !== null ? ` · ${duration}` : ""}
            {" · "}
            {run.data.ended_at
              ? `ended ${formatRelative(run.data.ended_at)}`
              : `updated ${formatViewerTimestamp(run.data.last_event_at)}`}
          </span>
          {owned && run.data.ended_at === null ? (
            <EndRun
              workflowId={workflowId}
              lane={run.data.lane}
              name={run.data.name}
              onEnded={() => void run.refetch()}
            />
          ) : null}
          {sourceUrl || showDownload ? (
            <div className="ml-auto flex flex-wrap items-center gap-2">
              {sourceUrl ? (
                <a
                  className="button-secondary"
                  href={sourceUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  Source
                </a>
              ) : null}
              {showDownload ? (
                <button
                  type="button"
                  className="button-secondary"
                  disabled={download.running}
                  onClick={() => void download.start()}
                >
                  {download.running ? "Downloading…" : downloadLabel}
                </button>
              ) : null}
            </div>
          ) : null}
          {showDownload && download.error ? (
            <p role="alert" className="w-full font-mono text-[11.5px] text-err">
              {download.error}
            </p>
          ) : null}
        </div>
      </header>
      {run.isError ? (
        <RunFailure
          missing={false}
          onRetry={() => void run.refetch()}
          className="border-b border-border px-4 py-2"
        />
      ) : null}
      {sessions.length === 0 ? (
        <StatusLine text={run.data.ended_at !== null ? "No sessions." : "No sessions yet."} />
      ) : (
        <>
          <WorkflowRunAgents
            agents={agents}
            sessions={effectiveSessions}
            selectedSessionId={selectedId}
            onSelectSession={handleSelect}
          />
          <div className="flex shrink-0 flex-col lg:grid lg:min-h-0 lg:flex-1 lg:grid-cols-[19rem_minmax(0,1fr)]">
            {/* 2026-12-31 (QA-APP-BATCH2): 40dvh with Agents open clipped the transcript to 0px on 390px phones. */}
            <nav
              aria-label="Sessions"
              className="max-h-[24dvh] shrink-0 overflow-y-auto border-b border-border p-3 lg:max-h-none lg:min-h-0 lg:border-b-0 lg:border-r"
            >
              <ul className="space-y-1">
                {rows.map(({ session, level }) => (
                  <li
                    key={session.session_id}
                    aria-level={level}
                    style={{ paddingLeft: `${(level - 1) * 0.75}rem` }}
                  >
                    <button
                      type="button"
                      aria-pressed={session.session_id === selectedId}
                      onClick={() => handleSelect(session.session_id)}
                      className="button-secondary flex w-full flex-col items-start gap-1 text-left aria-pressed:border-accent aria-pressed:text-accent"
                    >
                      <span className="flex w-full items-center justify-between gap-2">
                        <span className="truncate font-medium">{sessionLabel(session)}</span>
                        <RunStatusChip ended={session.ended_at !== null} />
                      </span>
                      <span className="font-mono text-[10.5px] text-faint">
                        {session.cli}
                        {" · "}
                        {session.step_count === 1 ? "1 step" : `${session.step_count} steps`}
                        {" · "}
                        {formatViewerTimestamp(session.last_event_at)}
                      </span>
                    </button>
                  </li>
                ))}
              </ul>
            </nav>
            <SessionPane
              session={selectedSession}
              agents={agents}
              onSelectSession={handleSelect}
              runHasGatewayCost={formatWorkflowGatewayCost(run.data.gateway_cost) !== null}
              stream={stream}
              capabilities={capabilities}
              onTranscriptDrawn={noteTranscriptDrawn}
            />
          </div>
        </>
      )}
    </div>
  );
}

/** Overlay REST gateway cost or helper suppression so stream state never clears it. */
function overlaySessionCost(
  transcript: Transcript,
  session: WorkflowSession,
  runHasGatewayCost: boolean,
): Transcript {
  if (formatWorkflowGatewayCost(session.gateway_cost) !== null) {
    return {
      ...transcript,
      gatewayCost: session.gateway_cost,
      costUsd: null,
      costMeasurementSource: null,
      hideMissingCost: true,
    };
  }
  if (session.gateway_cost_included_in_parent && runHasGatewayCost) {
    return {
      ...transcript,
      gatewayCost: null,
      costUsd: null,
      costMeasurementSource: null,
      hideMissingCost: true,
    };
  }
  return transcript;
}

/** Render stream banners and the active lane's transcript inside `ModuleHost`. */
function SessionPane({
  session,
  agents,
  onSelectSession,
  runHasGatewayCost,
  stream,
  capabilities,
  onTranscriptDrawn,
}: {
  session: WorkflowSession | undefined;
  agents: readonly WorkflowAgent[];
  onSelectSession: (sessionId: string) => void;
  runHasGatewayCost: boolean;
  stream: WorkflowSessionStreamResult;
  capabilities: ModuleHostProps["capabilities"];
  onTranscriptDrawn: () => void;
}) {
  if (!session) return null;
  const hasSteps = stream.stepCount > 0 && stream.transcript !== undefined;
  let paneBody: ReactNode = null;
  if (hasSteps) {
    const transcript = overlaySessionCost(stream.transcript!, session, runHasGatewayCost);
    paneBody = (
      <ModuleHost
        layout={trialReviewLayout}
        slot="transcript"
        resources={{ transcript }}
        actions={{}}
        capabilities={capabilities}
        className="h-full"
        onModuleDrawn={onTranscriptDrawn}
      />
    );
  } else if (stream.isPending && session.step_count > 0) {
    paneBody = <StatusLine text="Loading session…" />;
  } else if (!stream.error) {
    paneBody = <StatusLine text="No steps yet." />;
  }
  return (
    <div className="flex min-h-0 min-w-0 flex-col overflow-clip max-lg:h-[65dvh] max-lg:shrink-0">
      <SessionChainNav
        agents={agents}
        selectedSessionId={session.session_id}
        onSelectSession={onSelectSession}
      />
      {stream.reconnecting ? (
        <p
          role="status"
          className="border-b border-warn/50 bg-warn-dim px-4 py-2 font-mono text-[11.5px] text-warn"
        >
          Stream lost. Reconnecting…
        </p>
      ) : null}
      {stream.error ? (
        <p
          role="alert"
          className="border-b border-err/40 bg-err-dim px-4 py-2 font-mono text-[11.5px] text-err"
        >
          {stream.error.message}
        </p>
      ) : null}
      <div className="min-h-0 flex-1 overflow-y-auto">{paneBody}</div>
    </div>
  );
}
