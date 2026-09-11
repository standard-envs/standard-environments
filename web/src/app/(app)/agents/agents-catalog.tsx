"use client";

import Link from "next/link";
import { useState } from "react";

import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import {
  AGENT_ORIGINS,
  AGENT_STATUSES,
  type AgentCatalogEntry,
} from "@/data/agent-catalog-client";
import { useAgentCatalog } from "@/data/agent-catalog-hooks";
import { useIdentity } from "@/lib/identity";

const ORIGIN_LABELS = {
  benchmark_native: "Benchmark-native",
  harbor_native: "Harbor built-in",
};
const STATUS_LABELS = {
  discovered: "Discovered",
  adapting: "Adapting",
  validated: "Validated",
  blocked: "Blocked",
};
const STATUS_NOTES = {
  discovered:
    "Identified in the source repository. Harbor integration has not been validated.",
  adapting:
    "Harbor integration evidence is still in progress. Check task launch for availability with your credentials and model route.",
  validated:
    "Integration evidence is recorded. Availability still depends on your credentials, model route, and task.",
  blocked: "Integration is blocked. See the reasons below.",
};
const CONTROL_CLASS =
  "mt-1 h-9 w-full rounded-lg border border-border bg-bg px-3 text-sm text-text";

/** Catalog links may come from third-party provenance. Only web URLs are navigable. */
function sourceHref(value: string | null): string | null {
  if (!value) return null;
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) ? url.href : null;
  } catch {
    return null;
  }
}

function AgentCard({ agent }: { agent: AgentCatalogEntry }) {
  const source = sourceHref(agent.upstreamUrl);

  return (
    <article id={agent.id} className="surface-card min-w-0 p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="text-xs text-faint">{agent.family}</p>
          <h2 className="mt-1 break-words text-lg font-semibold tracking-tight">
            {agent.name}
          </h2>
        </div>
        <div className="flex flex-wrap gap-2">
          <Chip>{ORIGIN_LABELS[agent.origin]}</Chip>
          <Chip
            tone={
              agent.status === "validated"
                ? "ok"
                : agent.status === "blocked"
                  ? "warn"
                  : "neutral"
            }
          >
            {STATUS_LABELS[agent.status]}
          </Chip>
        </div>
      </div>

      {agent.description ? (
        <p className="mt-3 text-sm leading-relaxed text-muted">
          {agent.description}
        </p>
      ) : null}
      <p className="mt-3 text-xs leading-relaxed text-muted">
        {agent.origin === "harbor_native" && agent.status === "discovered"
          ? "Included with the pinned Harbor runtime. Check task launch for availability with your credentials and model route."
          : STATUS_NOTES[agent.status]}
      </p>

      {agent.blockers.length > 0 ? (
        <ul
          aria-label={`${agent.name} blockers`}
          className="mt-2 list-disc space-y-1 pl-5 text-xs text-warn"
        >
          {agent.blockers.map((blocker) => (
            <li key={blocker}>{blocker}</li>
          ))}
        </ul>
      ) : null}

      <div className="mt-4 flex flex-wrap items-center gap-3 text-xs">
        {source ? (
          <a
            href={source}
            target="_blank"
            rel="noreferrer"
            className="text-accent underline"
          >
            Upstream repository{" "}
            <span className="sr-only">
              {` for ${agent.name} (opens in a new tab)`}
            </span>
          </a>
        ) : null}
        {agent.license ? (
          <span className="text-faint">License: {agent.license}</span>
        ) : null}
      </div>

      <details className="mt-4 border-t border-border pt-3 text-xs">
        <summary className="cursor-pointer font-medium text-accent">
          Source and integration details
          <span className="sr-only"> for {agent.name}</span>
        </summary>
        <dl className="mt-3 grid gap-3 break-words text-muted">
          <div>
            <dt className="font-medium text-text">Catalog identifier</dt>
            <dd className="mt-1 font-mono">{agent.id}</dd>
          </div>
          <div>
            <dt className="font-medium text-text">Reviewed revision</dt>
            <dd className="mt-1 break-all font-mono">
              {agent.upstreamRevision ?? "Not recorded"}
            </dd>
          </div>
          {agent.sourcePaths.length > 0 ? (
            <div>
              <dt className="font-medium text-text">Source entrypoints</dt>
              <dd className="mt-1">
                <ul className="space-y-1 font-mono">
                  {agent.sourcePaths.map((path) => (
                    <li key={path} className="break-all">
                      {path}
                    </li>
                  ))}
                </ul>
              </dd>
            </div>
          ) : null}
          <div>
            <dt className="font-medium text-text">Associated benchmarks</dt>
            <dd className="mt-1">
              {agent.benchmarkIds.length > 0 ? (
                <ul className="flex flex-wrap gap-x-3 gap-y-1">
                  {agent.benchmarkIds.map((benchmark) => (
                    <li key={benchmark}>
                      <Link
                        href={`/benchmarks?q=${encodeURIComponent(benchmark)}`}
                        className="text-accent underline"
                      >
                        {benchmark}
                      </Link>
                    </li>
                  ))}
                </ul>
              ) : (
                "No benchmark-specific association recorded"
              )}
            </dd>
          </div>
          {agent.variants.length > 0 ? (
            <div>
              <dt className="font-medium text-text">Harness variants</dt>
              <dd className="mt-1">
                <ul className="flex flex-wrap gap-x-3 gap-y-1">
                  {agent.variants.map((variant) => (
                    <li key={variant}>{variant}</li>
                  ))}
                </ul>
              </dd>
            </div>
          ) : null}
          {agent.runtimeRequirements.length > 0 ? (
            <div>
              <dt className="font-medium text-text">Requirements</dt>
              <dd className="mt-1">
                <ul className="list-disc space-y-1 pl-5">
                  {agent.runtimeRequirements.map((requirement) => (
                    <li key={requirement}>{requirement}</li>
                  ))}
                </ul>
              </dd>
            </div>
          ) : null}
          <div>
            <dt className="font-medium text-text">
              Source and validation evidence
            </dt>
            <dd className="mt-1">
              {agent.evidence.length > 0 ? (
                <ul className="list-disc space-y-1 pl-5">
                  {agent.evidence.map((evidence) => {
                    const evidenceHref = sourceHref(evidence);
                    return (
                      <li key={evidence} className="break-all">
                        {evidenceHref ? (
                          <a
                            href={evidenceHref}
                            target="_blank"
                            rel="noreferrer"
                            className="text-accent underline"
                          >
                            {evidence}{" "}
                            <span className="sr-only">
                              {` (evidence for ${agent.name}, opens in a new tab)`}
                            </span>
                          </a>
                        ) : (
                          evidence
                        )}
                      </li>
                    );
                  })}
                </ul>
              ) : (
                "No evidence recorded"
              )}
            </dd>
          </div>
          {agent.docsPath ? (
            <div>
              <dt className="font-medium text-text">
                Maintained documentation
              </dt>
              <dd className="mt-1 break-all font-mono">{agent.docsPath}</dd>
            </div>
          ) : null}
        </dl>
      </details>
    </article>
  );
}

export function AgentsCatalog() {
  const { identity } = useIdentity();
  const catalog = useAgentCatalog(identity.userId);
  const [query, setQuery] = useState("");
  const [origin, setOrigin] = useState("");
  const [status, setStatus] = useState("");
  const [family, setFamily] = useState("");

  const items = catalog.data?.items ?? [];
  const families = [...new Set(items.map((item) => item.family))].sort();
  const search = query.trim().toLowerCase();
  const filtered = items.filter(
    (item) =>
      (!origin || item.origin === origin) &&
      (!status || item.status === status) &&
      (!family || item.family === family) &&
      (!search ||
        [
          item.name,
          item.id,
          item.family,
          item.description,
          ...item.benchmarkIds,
        ]
          .join(" ")
          .toLowerCase()
          .includes(search)),
  );
  const hasFilters = Boolean(query || origin || status || family);

  function clearFilters() {
    setQuery("");
    setOrigin("");
    setStatus("");
    setFamily("");
  }

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        eyebrow="harness library"
        title="Agents & harnesses"
        description="Explore Harbor's built-in harnesses and the agents used by benchmark authors."
      />
      <div className="mx-auto max-w-5xl p-4 sm:p-5">
        <p className="max-w-3xl text-sm leading-relaxed text-muted">
          Compare agent families, inspect their original implementations, and
          follow their Harbor integration. Choose an available harness when
          launching a task from{" "}
          <Link href="/benchmarks" className="text-accent underline">
            Benchmarks
          </Link>
          .
        </p>
        <div className="mt-5 grid gap-3 sm:grid-cols-2 lg:grid-cols-[2fr_1fr_1fr_1fr]">
          <label className="text-xs text-muted">
            Search agents
            <input
              type="search"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="Name, family, or benchmark"
              className={CONTROL_CLASS}
            />
          </label>
          <label className="text-xs text-muted">
            Origin
            <select
              value={origin}
              onChange={(event) => setOrigin(event.target.value)}
              className={CONTROL_CLASS}
            >
              <option value="">All origins</option>
              {AGENT_ORIGINS.map((value) => (
                <option key={value} value={value}>
                  {ORIGIN_LABELS[value]}
                </option>
              ))}
            </select>
          </label>
          <label className="text-xs text-muted">
            Integration status
            <select
              value={status}
              onChange={(event) => setStatus(event.target.value)}
              className={CONTROL_CLASS}
            >
              <option value="">All statuses</option>
              {AGENT_STATUSES.map((value) => (
                <option key={value} value={value}>
                  {STATUS_LABELS[value]}
                </option>
              ))}
            </select>
          </label>
          <label className="text-xs text-muted">
            Family
            <select
              value={family}
              onChange={(event) => setFamily(event.target.value)}
              className={CONTROL_CLASS}
            >
              <option value="">All families</option>
              {families.map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </select>
          </label>
        </div>

        {hasFilters ? (
          <button
            type="button"
            className="mt-3 text-xs text-accent underline"
            onClick={clearFilters}
          >
            Clear filters
          </button>
        ) : null}

        {catalog.isPending ? (
          <p role="status" className="mt-5 text-sm text-faint">
            Loading agents and harnesses…
          </p>
        ) : catalog.error ? (
          <div role="alert" className="mt-5 text-sm text-err">
            <p>{catalog.error.message}</p>
            <button
              type="button"
              className="mt-2 underline"
              onClick={() => void catalog.refetch()}
            >
              Retry
            </button>
          </div>
        ) : (
          <>
            <p role="status" className="mt-5 text-xs text-faint">
              {filtered.length} of {items.length} harnesses
            </p>
            {filtered.length === 0 ? (
              <p className="mt-4 text-sm text-muted">
                {hasFilters
                  ? "No harnesses match these filters. Try a broader search or clear filters."
                  : "No agents have been cataloged yet."}
              </p>
            ) : (
              <div className="mt-3 grid gap-4">
                {filtered.map((agent) => (
                  <AgentCard key={agent.id} agent={agent} />
                ))}
              </div>
            )}
          </>
        )}
      </div>
    </div>
  );
}
