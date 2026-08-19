"use client";

import type { AgentRosterEntry } from "@/contracts";

export function AgentSelector({
  agents,
  value,
  onChange,
  isLoading = false,
}: {
  agents: readonly AgentRosterEntry[];
  value: string;
  onChange: (name: string) => void;
  isLoading?: boolean;
}) {
  return (
    <div className="flex items-center gap-1.5">
      <label htmlFor="agent-selector" className="sr-only">
        Agent
      </label>
      <select
        id="agent-selector"
        aria-label="Agent"
        className="h-7 max-w-[330px] rounded-sm border border-border bg-bg px-2 font-mono text-[11px] text-muted disabled:opacity-50"
        value={value}
        onChange={(event) => onChange(event.target.value)}
        disabled={isLoading || agents.length === 0}
      >
        <option value="" disabled>
          {isLoading ? "loading agents…" : "select an agent"}
        </option>
        {agents.map((agent) => (
          <option
            key={agent.name}
            value={agent.name}
            disabled={agent.state !== "available"}
            title={agent.reason}
          >
            {agent.name}
            {agent.reason ? ` — ${agent.reason}` : ""}
          </option>
        ))}
      </select>
      <span className="sr-only" aria-live="polite">
        {agents
          .filter((agent) => agent.state === "unavailable")
          .map((agent) => agent.reason)
          .join(" ")}
      </span>
    </div>
  );
}
