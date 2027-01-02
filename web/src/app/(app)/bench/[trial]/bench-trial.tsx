"use client";

/**
 * The trajectory and diagnostics surface (SPEC §8.4a, §8.4i).
 *
 * The page's only jobs are fetching, assembling the resource envelope, and
 * placing two `ModuleHost` slots. Everything visible is a module, so this
 * file has no rendering logic to diverge from the workbench's — which is the
 * property SPEC §6.3 exists to buy and the reason rl-studio's 93 views could
 * never be refactored together.
 */

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";

import { Chip } from "@/components/ui/chip";
import { EntityChip } from "@/components/ui/entity-chip";
import type { ResourceEnvelope } from "@/modules/types";
import {
  fetchTrialRecord,
  getTrialEntry,
  taskTrialsFor,
  validityGateFor,
  verifierArtifactsFor,
} from "@/data/real";
import { diagnosticsLayout } from "@/data/layouts";
import { useIdentity } from "@/lib/identity";
import { formatUsd } from "@/lib/utils";
import { ModuleHost } from "@/modules/host";

export function BenchTrial({ trialId }: { trialId: string }) {
  const { capabilities } = useIdentity();
  const entry = getTrialEntry(trialId);
  const taskName = entry?.taskName ?? null;

  const record = useQuery({
    queryKey: ["real-trial", trialId],
    queryFn: () => fetchTrialRecord(trialId),
    // Trial artifacts are immutable once written — a completed trial never
    // changes, so refetching one is pure waste.
    staleTime: Infinity,
    // Nothing to fetch for an id the corpus does not hold; the page renders
    // its own "no such trial" state below.
    enabled: entry !== undefined,
  });

  /* Not hand-memoized: React Compiler is on for this repo and does it, and a
     manual `useMemo` here reads `taskName` through an optional chain the
     compiler cannot prove stable, so it bails out of optimizing the whole
     component rather than the one value. The three lookups are synchronous
     reads over bundled JSON. */
  const resources: ResourceEnvelope = {
    trajectory: record.data?.trajectory,
    verifier: verifierArtifactsFor(trialId),
    validityGate: validityGateFor(entry?.taskId ?? null, entry?.taskDigest ?? null),
    taskTrials: taskTrialsFor(
      taskName ?? "",
      entry?.taskId ?? null,
      entry?.taskDigest ?? null,
    ),
  };

  if (!entry) {
    return (
      <Centered
        title="No such trial"
        detail={`"${trialId}" is not in the vendored corpus. Re-run scripts/extract-trials.mjs to add a job.`}
      />
    );
  }

  return (
    <div className="grid h-full grid-cols-1 grid-rows-[auto_1fr] min-h-0 min-w-0 overflow-clip">
      <header className="workspace-header flex min-h-[45px] shrink-0 flex-wrap items-center gap-x-2.5 gap-y-1.5 px-3.5 py-1.5">
        <Link href="/bench" className="shrink-0 text-[13px] text-muted hover:text-text">
          bench
        </Link>
        <span className="shrink-0 text-faint">/</span>
        <b className="shrink-0 font-mono text-[12.5px] font-medium">{entry.taskName}</b>
        <EntityChip kind="agent" value={entry.agent} />
        {entry.model ? <EntityChip kind="model" value={entry.model} /> : null}
        {/* The bench reads the bundled corpus index (data/real), which carries no `solved`
            fact and no reward map, so full marks is its pass line, as for corpus runs
            on the task page (`passes`). */}
        <Chip tone={entry.reward === null ? "warn" : entry.reward >= 1 ? "ok" : "err"}>
          {entry.reward === null ? "void" : entry.reward.toFixed(2)}
        </Chip>
        {entry.costUsd !== null ? <Chip>{formatUsd(entry.costUsd)}</Chip> : null}
        <div className="flex-1" />
        <span className="shrink-0 font-mono text-[10.5px] text-faint">{entry.jobName}</span>
      </header>

      {record.isPending ? (
        <Centered
          title="loading trajectory…"
          detail={`${(entry.bytes / 1024).toFixed(0)} KB of ATIF, fetched rather than bundled.`}
        />
      ) : record.error ? (
        <Centered title="Failed to load trajectory" detail={(record.error as Error).message} />
      ) : (
        <div className="grid min-h-0 grid-cols-1 min-w-0 overflow-x-auto lg:grid-cols-[minmax(420px,1.15fr)_1px_minmax(400px,1fr)]">
          <ModuleHost
            layout={diagnosticsLayout}
            slot="trajectory"
            resources={resources}
            actions={{}}
            capabilities={capabilities}
            className="h-full"
          />
          <div className="hidden bg-border lg:block" />
          {/* Corpus trials are read-only; leaving actions empty lets VerifierPanel hide Run gate. */}
          <ModuleHost
            layout={diagnosticsLayout}
            slot="diagnostics"
            resources={resources}
            actions={{}}
            capabilities={capabilities}
            className="h-full border-t border-border lg:border-t-0"
          />
        </div>
      )}
    </div>
  );
}

function Centered({ title, detail }: { title: string; detail: string }) {
  return (
    <div className="grid h-full place-content-center justify-items-center gap-2 p-10 text-center">
      <h1 className="text-sm font-medium text-muted">{title}</h1>
      <p className="max-w-[380px] font-mono text-[11.5px] leading-relaxed text-faint">{detail}</p>
    </div>
  );
}
