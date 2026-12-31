"use client";

import { Fragment, useId, useMemo, useState } from "react";

import { Chip } from "@/components/ui/chip";
import type { WorkflowAgent, WorkflowSession } from "@/data/workflow-runs-client";
import {
  formatWorkflowCacheHitRate,
  formatWorkflowEstimatedCost,
  formatWorkflowModelCalls,
  formatWorkflowNetTokens,
  formatWorkflowTimeSpan,
  formatWorkflowToolErrorCoverageTitle,
  formatWorkflowToolsSummary,
  formatWorkflowUsageCoverageTitle,
} from "@/lib/retained-metrics";

/** Build a stable row key separating seats from seatless CLIs with the same name. */
export function agentRowKey(agent: Pick<WorkflowAgent, "seat" | "label">): string {
  return `${agent.seat === null ? "cli" : "seat"}:${agent.label}`;
}

/** Per-agent rollup table above the transcript with expandable numbered sessions. */
export function WorkflowRunAgents({
  agents,
  sessions,
  selectedSessionId,
  onSelectSession,
}: {
  readonly agents: readonly WorkflowAgent[];
  readonly sessions: readonly WorkflowSession[];
  readonly selectedSessionId: string | null;
  readonly onSelectSession: (sessionId: string) => void;
}) {
  const baseId = useId();
  const [expandedKeys, setExpandedKeys] = useState<ReadonlySet<string>>(() => new Set());
  const sessionsById = useMemo(
    () => new Map(sessions.map((session) => [session.session_id, session])),
    [sessions],
  );

  if (agents.length === 0) return null;

  /** Toggle one agent row's numbered session list open or closed. */
  const toggleAgent = (key: string) => {
    setExpandedKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  return (
    <section aria-label="Agents" className="shrink-0 border-b border-border px-4 py-2">
      <details open>
        <summary className="cursor-pointer select-none font-mono text-[11px] font-medium text-muted">
          Agents ({agents.length})
        </summary>
        <div className="mt-1.5 max-h-[28dvh] overflow-auto">
          <table className="w-full whitespace-nowrap text-left font-mono text-[11px] [&_td]:py-1 [&_td]:pr-4 [&_th]:py-1 [&_th]:pr-4 [&_th]:font-medium [&_th]:text-muted">
            <thead className="border-b border-border-soft">
              <tr>
                <th>Agent</th>
                <th>Sessions</th>
                <th>Steps</th>
                <th>Tokens</th>
                <th>Net tokens</th>
                <th>Cache hit</th>
                <th>Model calls</th>
                <th>Tools / errors</th>
                <th>Duration</th>
                <th>Cost</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border-soft">
              {agents.map((agent, agentIndex) => {
                const key = agentRowKey(agent);
                const expanded = expandedKeys.has(key);
                const hasActive =
                  selectedSessionId !== null && agent.session_ids.includes(selectedSessionId);
                const duration = formatWorkflowTimeSpan(agent.started_at, agent.last_activity_at);
                const cost = formatWorkflowEstimatedCost(
                  agent.estimated_cost_usd,
                  agent.priced_sessions,
                  agent.total_sessions,
                );
                const measuredSessions =
                  agent.metrics !== null &&
                  agent.metrics !== undefined &&
                  agent.metrics.measured_sessions > 0 &&
                  agent.metrics.measured_sessions < agent.metrics.total_sessions
                    ? agent.metrics.measured_sessions
                    : null;
                const netTokens = formatWorkflowNetTokens(agent.metrics);
                const cacheHit = formatWorkflowCacheHitRate(agent.metrics);
                const modelCalls = formatWorkflowModelCalls(agent.metrics);
                const tools = formatWorkflowToolsSummary(agent.metrics);
                const panelId = `${baseId}-agent-${agentIndex}`;
                return (
                  <Fragment key={key}>
                    <tr className={hasActive ? "bg-elev/60" : undefined}>
                      <td>
                        {agent.session_ids.length > 0 ? (
                          <button
                            type="button"
                            aria-expanded={expanded}
                            aria-controls={expanded ? panelId : undefined}
                            onClick={() => toggleAgent(key)}
                            className={`inline-flex items-center gap-1.5 text-left font-medium hover:text-accent ${hasActive ? "text-accent" : "text-text"}`}
                          >
                            <span aria-hidden="true">{expanded ? "▾" : "▸"}</span>
                            <span>{agent.label}</span>
                          </button>
                        ) : (
                          <span className="font-medium text-text">{agent.label}</span>
                        )}
                      </td>
                      <td className="tabular-nums">
                        {measuredSessions !== null
                          ? `${agent.total_sessions} (${measuredSessions} measured)`
                          : agent.total_sessions}
                      </td>
                      <td className="tabular-nums">{agent.step_count.toLocaleString()}</td>
                      <td className="tabular-nums">
                        {agent.total_tokens !== null ? agent.total_tokens.toLocaleString() : "—"}
                      </td>
                      <td
                        className="tabular-nums"
                        title={formatWorkflowUsageCoverageTitle(agent.metrics, "net_tokens")}
                      >
                        {netTokens ?? "—"}
                      </td>
                      <td
                        className="tabular-nums"
                        title={formatWorkflowUsageCoverageTitle(agent.metrics, "cache_hit_rate")}
                      >
                        {cacheHit ?? "—"}
                      </td>
                      <td className="tabular-nums">{modelCalls ?? "—"}</td>
                      <td
                        className="tabular-nums"
                        title={formatWorkflowToolErrorCoverageTitle(agent.metrics)}
                      >
                        {tools ?? "—"}
                      </td>
                      <td className="tabular-nums">{duration ?? "—"}</td>
                      <td className="tabular-nums">{cost ?? "—"}</td>
                    </tr>
                    {expanded && agent.session_ids.length > 0 ? (
                      <tr id={panelId} className="bg-elev/30">
                        <td colSpan={10} className="!py-1.5 !pl-5">
                          <ul
                            aria-label={`${agent.label} sessions`}
                            className="flex flex-wrap items-center gap-1.5"
                          >
                            {agent.session_ids.map((sessionId, index) => {
                              const session = sessionsById.get(sessionId);
                              const active = sessionId === selectedSessionId;
                              const total = agent.session_ids.length;
                              return (
                                <li key={sessionId}>
                                  <button
                                    type="button"
                                    aria-pressed={active}
                                    onClick={() => onSelectSession(sessionId)}
                                    className="button-secondary flex items-center gap-1.5 px-2 py-1 text-[10.5px] aria-pressed:border-accent aria-pressed:text-accent"
                                  >
                                    <span>
                                      {index + 1} of {total}
                                    </span>
                                    {session ? (
                                      <>
                                        <span className="text-faint">
                                          {session.step_count === 1
                                            ? "1 step"
                                            : `${session.step_count} steps`}
                                        </span>
                                        <Chip tone={session.ended_at ? "ok" : "accent"}>
                                          {session.ended_at ? "ended" : "running"}
                                        </Chip>
                                      </>
                                    ) : null}
                                  </button>
                                </li>
                              );
                            })}
                          </ul>
                        </td>
                      </tr>
                    ) : null}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      </details>
    </section>
  );
}

/** Previous/Next chaining bar for stepping through the active agent's sessions. */
export function SessionChainNav({
  agents,
  selectedSessionId,
  onSelectSession,
}: {
  readonly agents: readonly WorkflowAgent[];
  readonly selectedSessionId: string | null;
  readonly onSelectSession: (sessionId: string) => void;
}) {
  if (!selectedSessionId) return null;
  const activeAgent = agents.find((agent) => agent.session_ids.includes(selectedSessionId));
  if (!activeAgent || activeAgent.session_ids.length <= 1) return null;
  const index = activeAgent.session_ids.indexOf(selectedSessionId);
  if (index < 0) return null;
  const total = activeAgent.session_ids.length;
  return (
    <div
      role="region"
      aria-label="Session navigation"
      className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-elev/40 px-4 py-2"
    >
      <span className="font-mono text-[11px] text-muted">
        {activeAgent.label} · Session {index + 1} of {total}
      </span>
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          className="button-secondary"
          disabled={index <= 0}
          onClick={() => onSelectSession(activeAgent.session_ids[index - 1]!)}
        >
          Previous session
        </button>
        <button
          type="button"
          className="button-secondary"
          disabled={index >= total - 1}
          onClick={() => onSelectSession(activeAgent.session_ids[index + 1]!)}
        >
          Next session
        </button>
      </div>
    </div>
  );
}
