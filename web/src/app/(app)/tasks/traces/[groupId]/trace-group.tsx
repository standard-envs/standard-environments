"use client";

import { type UseQueryResult, useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";

import { TRACE_TO_SKILL, TraceStatusChip, traceAccess } from "@/components/agent-traces";
import type { AtifTrajectory } from "@/contracts/atif";
import { useChatAccess } from "@/data/chat-access";
import { DatasetRequestError } from "@/data/dataset-client";
import { diagnosticsLayout } from "@/data/layouts";
import { fetchTraceGroup, traceKeys, traceLaneQuery, type TraceLane } from "@/data/traces-client";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { ModuleHost, type ModuleHostProps } from "@/modules/host";

/** One trace group's page, behind the same launch switch as Workflows' Agent traces section. */
export function TraceGroupView({ groupId }: { groupId: string }) {
  const access = traceAccess(useChatAccess(TRACE_TO_SKILL));
  if (access === "failed") return <p role="alert" className="p-6 text-sm text-err">Could not check whether agent traces are open to your account.</p>;
  // Also the answer when no trace-to-skill plugin ships (launch options 404): no account can open
  // traces then either, so the sentence holds, and the builder page words that state the same way.
  if (access === "shut") return <p role="alert" className="p-6 text-sm text-warn">Agent traces are not open to your account.</p>;
  // Keyed by group: Next keys a dynamic segment without its value, so moving to another group
  // would otherwise keep the last group's picked lane and its cached transcript.
  return access === "open" ? <TraceGroupBody key={groupId} groupId={groupId} /> : <Loading />;
}

/** The page's status while the launch switch or the group is still being read. */
function Loading() {
  return <p role="status" className="p-6 font-mono text-[11px] text-faint">Loading trace group…</p>;
}

/** The group's status and lane tree, re-read on its folder's subject, with the chosen lane in the viewer. */
function TraceGroupBody({ groupId }: { groupId: string }) {
  const { identity, capabilities } = useIdentity();
  const key = traceKeys.group(identity.userId, groupId);
  const group = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchTraceGroup(groupId, signal) });
  useLiveSubjects([liveSubject.traceFolder(group.data?.folder_id)], key);
  const [picked, setPicked] = useState<string | null>(null);
  // Review note: a pick is not checked against a re-read tree, because no code removes a lane from a
  // group that stays: lanes go only by the cascade of their group's delete, which re-reads into 404.
  const laneId = picked ?? group.data?.lanes[0]?.lane_id ?? null;
  const lane = useQuery({ ...traceLaneQuery(identity.userId, laneId ?? ""), enabled: laneId !== null && group.data?.status === "ready" });

  const missing = group.error instanceof DatasetRequestError && group.error.status === 404;
  // A gone or never-read group takes the page; any other failed re-read keeps what it showed.
  if (missing || (group.isError && !group.data)) {
    return <GroupFailure missing={missing} onRetry={() => void group.refetch()} className="p-6" />;
  }
  if (!group.data) return <Loading />;
  let placeholder: string | null = null;
  if (group.data.status === "uploaded" || group.data.status === "converting") placeholder = "Lanes play once the group is ready.";
  else if (lane.isLoading) placeholder = "Loading lane…";
  else if (group.data.lanes.length === 0) placeholder = "This group has no lanes.";
  return (
    <div className="flex h-[calc(100dvh-3.5rem)] min-h-0 flex-col">
      <header className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
        <Link className="button-secondary" href="/tasks?section=workflows">Workflows</Link>
        <h1 className="text-[15px] font-medium">{group.data.label}</h1>
        <span className="font-mono text-[10.5px] text-muted">{group.data.source}</span>
        <TraceStatusChip status={group.data.status} />
        {group.data.status === "failed" && group.data.failure ? <span className="text-[11px] text-err">{group.data.failure}</span> : null}
      </header>
      {group.isError ? <GroupFailure missing={false} onRetry={() => void group.refetch()} className="border-b border-border px-4 py-2" /> : null}
      <div className="grid min-h-0 flex-1 grid-cols-1 lg:grid-cols-[18rem_minmax(0,1fr)]">
        <nav aria-label="Lanes" className="min-h-0 overflow-y-auto border-b border-border p-3 lg:border-b-0 lg:border-r">
          <LaneTree lanes={group.data.lanes} selected={laneId} onSelect={setPicked} />
        </nav>
        <LanePane lane={lane} placeholder={placeholder} capabilities={capabilities} />
      </div>
    </div>
  );
}

/** Why the group read failed: not found, or a failure another read may fix, with Retry. */
function GroupFailure({ missing, onRetry, className }: { missing: boolean; onRetry: () => void; className: string }) {
  return (
    <p role="alert" className={`flex flex-wrap items-center gap-2 text-sm text-err ${className}`}>
      {missing ? "This trace group was not found." : "Could not load this trace group."}
      {missing ? null : <button type="button" className="button-secondary" onClick={onRetry}>Retry</button>}
    </p>
  );
}

/** The viewer pane: the lane's read error with Retry unless the route refused it, its trajectory
 *  in the viewer, or why nothing plays yet. */
function LanePane({ lane, placeholder, capabilities }: {
  lane: UseQueryResult<AtifTrajectory>;
  placeholder: string | null;
  capabilities: ModuleHostProps["capabilities"];
}) {
  if (lane.isError) {
    // The route's 404 (not readable) and 413 (over the playback limit) are final; another read may fix the rest.
    const refused = lane.error instanceof DatasetRequestError && (lane.error.status === 404 || lane.error.status === 413);
    return (
      <p role="alert" className="flex flex-wrap items-center gap-2 p-6 text-sm text-err">
        {lane.error.message}
        {refused ? null : <button type="button" className="button-secondary" onClick={() => void lane.refetch()}>Retry</button>}
      </p>
    );
  }
  if (lane.data) {
    return (
      <ModuleHost
        layout={diagnosticsLayout}
        slot="trajectory"
        resources={{ trajectory: lane.data }}
        actions={{}}
        capabilities={capabilities}
        className="h-full"
      />
    );
  }
  if (placeholder) return <p role="status" className="p-6 font-mono text-[11px] text-faint">{placeholder}</p>;
  return null;
}

/** The lane tree in reading order with each lane's level, walked from a stack: nested lists
 *  overflow the stack near 2,000 levels, and the API serves chains of any depth. */
function laneRows(lanes: TraceLane[]): { lane: TraceLane; level: number }[] {
  const rows: { lane: TraceLane; level: number }[] = [];
  const stack = lanes.map((lane) => ({ lane, level: 1 })).reverse();
  for (let row = stack.pop(); row; row = stack.pop()) {
    rows.push(row);
    for (let index = row.lane.children.length - 1; index >= 0; index -= 1) stack.push({ lane: row.lane.children[index], level: row.level + 1 });
  }
  return rows;
}

/** Lanes as one indented list: the lead first, each subagent after the lane that started it and one level deeper. */
function LaneTree({ lanes, selected, onSelect }: { lanes: TraceLane[]; selected: string | null; onSelect: (laneId: string) => void }) {
  return (
    <ul className="space-y-1">
      {laneRows(lanes).map(({ lane, level }) => (
        <li key={lane.lane_id} aria-level={level} style={{ paddingLeft: `${(level - 1) * 0.75}rem` }}>
          <button
            type="button"
            aria-pressed={lane.lane_id === selected}
            onClick={() => onSelect(lane.lane_id)}
            className="button-secondary flex w-full justify-between text-left aria-pressed:border-accent aria-pressed:text-accent"
          >
            <span>{lane.agent_id ?? (lane.parent_lane_id ? "Subagent" : "Lead")}</span>
            <span className="font-mono text-[10.5px] text-faint">{lane.harness} · {lane.event_count} events</span>
          </button>
        </li>
      ))}
    </ul>
  );
}
