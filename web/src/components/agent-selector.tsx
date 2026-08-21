"use client";

import type { AgentRosterEntry } from "@/contracts";

export function AgentSelector({
  agents,
  value,
  onChange,
  modelValue = "",
  onModelChange,
  isLoading = false,
}: {
  agents: readonly AgentRosterEntry[];
  value: string;
  onChange: (name: string) => void;
  modelValue?: string;
  onModelChange?: (name: string) => void;
  isLoading?: boolean;
}) {
  const modelChoices =
    agents.find((agent) => agent.name === value)?.modelCatalog.choices ?? [];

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
      {modelChoices.length > 0 ? (
        <>
          <label htmlFor="model-selector" className="sr-only">
            Model
          </label>
          <select
            id="model-selector"
            aria-label="Model"
            className="h-7 max-w-[330px] rounded-sm border border-border bg-bg px-2 font-mono text-[11px] text-muted disabled:opacity-50"
            value={modelValue}
            onChange={(event) => onModelChange?.(event.target.value)}
          >
            {modelChoices.map((model) => (
              <option key={model} value={model}>
                {model}
              </option>
            ))}
          </select>
        </>
      ) : null}
      <span className="sr-only" aria-live="polite">
        {agents
          .filter((agent) => agent.state === "unavailable")
          .map((agent) => agent.reason)
          .join(" ")}
      </span>
    </div>
  );
}
