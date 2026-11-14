"use client";

import Link from "next/link";
import { useState } from "react";

import {
  BenchmarkDeleteConfirm,
  canDeleteBenchmark,
  useBenchmarkDeletion,
} from "@/components/benchmark-delete";
import { BenchmarkSharing, canShareBenchmark } from "@/components/benchmark-sharing";
import { Chip } from "@/components/ui/chip";
import { RowMenu } from "@/components/ui/row-menu";
import type { CustomBenchmark } from "@/data/custom-benchmarks-client";
import { useTaxonomyRegistry } from "@/data/custom-benchmarks-hooks";
import { opensCampaign } from "@/lib/campaign-target";
import { useIdentity } from "@/lib/identity";

/** Registry labels by key, so a card shows words rather than keys. */
export function useTaxonomyLabels(): (key: string) => string {
  const registry = useTaxonomyRegistry();
  const labels = new Map(
    registry.data?.axes.flatMap((axis) => axis.terms.map((term) => [term.key, term.label])),
  );
  return (key) => labels.get(key) ?? key;
}

/** Links to the caller's own, shared or Community custom benchmarks, each with its task count, primary
    domain, every capability and a ⋯ menu: Share for an owner or operator until published, Delete when allowed. */
export function CustomBenchmarkCards({
  benchmarks,
  onStartCampaign,
  startHeld = false,
}: {
  benchmarks: readonly CustomBenchmark[];
  /** Offered on Community cards only: opens Start A Campaign on this benchmark. */
  onStartCampaign?: (benchmarkId: string) => void;
  startHeld?: boolean;
}) {
  // A delete that leaves runs archives the benchmark, and the list drops archived ones,
  // so its note is kept here, beside a link back to the page that can delete again.
  const [leftovers, setLeftovers] = useState<
    ReadonlyMap<string, { readonly name: string; readonly note: string }>
  >(new Map());
  const listed = new Set(benchmarks.map((benchmark) => benchmark.benchmarkId));
  const label = useTaxonomyLabels();
  return (
    <>
      {benchmarks.length > 0 ? (
      <ul className="grid gap-2 p-3 sm:grid-cols-2 lg:grid-cols-3">
        {benchmarks.map((benchmark) => (
          <BenchmarkCard
            key={benchmark.benchmarkId}
            benchmark={benchmark}
            label={label}
            onStartCampaign={onStartCampaign}
            startHeld={startHeld}
            onLeftover={(note) =>
              setLeftovers((current) =>
                new Map(current).set(benchmark.benchmarkId, { name: benchmark.name, note }),
              )
            }
          />
        ))}
      </ul>
      ) : null}
      {[...leftovers]
        .filter(([id]) => !listed.has(id))
        .map(([id, { name, note }]) => (
          <p key={id} role="status" className="px-4 pb-3 font-mono text-[11px] text-muted">
            {name}: {note}{" "}
            <Link href={`/benchmarks/custom/${id}`} className="underline">
              Open it to delete again
            </Link>
          </p>
        ))}
    </>
  );
}

/** One benchmark's card; its menu opens sharing or previews a delete in place, and a deleted card
    leaves the list. */
function BenchmarkCard({
  benchmark,
  label,
  onStartCampaign,
  startHeld,
  onLeftover,
}: {
  benchmark: CustomBenchmark;
  label: (key: string) => string;
  onStartCampaign?: (benchmarkId: string) => void;
  startHeld: boolean;
  onLeftover: (note: string) => void;
}) {
  const { identity, capabilities } = useIdentity();
  const removal = useBenchmarkDeletion(identity.userId, benchmark.benchmarkId);
  const [sharing, setSharing] = useState(false);
  const mayShare = canShareBenchmark(benchmark, identity.userId, capabilities.isAdmin);
  const mayDelete = capabilities.canWrite && (benchmark.ownerId === identity.userId || capabilities.isAdmin) && canDeleteBenchmark(benchmark, capabilities.isAdmin);
  return (
    <li className="relative flex flex-col gap-1">
      <Link
        href={`/benchmarks/custom/${benchmark.benchmarkId}`}
        className="flex flex-col gap-1 rounded-xl border border-border-soft bg-panel px-3 py-2.5 pr-10 transition-all hover:-translate-y-px hover:border-accent/45 hover:bg-elev"
      >
        <span className="flex items-center gap-2">
          <span className="text-[13px] font-medium">{benchmark.name}</span>
          <Chip>{benchmark.visibility === "public" ? "community" : "private"}</Chip>
        </span>
        {benchmark.visibility === "public" && benchmark.ownerName ? (
          <span className="font-mono text-[11px] text-faint">by {benchmark.ownerName}</span>
        ) : null}
        {/* Review note: only the primary domain but every capability is deliberate (#1793); the header lists every domain. */}
        <span className="font-mono text-[11px] text-muted">
          {benchmark.taskCount} {benchmark.taskCount === 1 ? "task" : "tasks"}
          {benchmark.domainKeys[0] ? ` · ${label(benchmark.domainKeys[0])}` : ""}
          {benchmark.capabilityKeys.length ? ` · ${benchmark.capabilityKeys.map(label).join(", ")}` : ""}
        </span>
        {benchmark.description ? (
          <span className="truncate text-[12px] text-muted">{benchmark.description}</span>
        ) : null}
      </Link>
      {onStartCampaign && opensCampaign(benchmark) ? (
        <button
          type="button"
          className="self-start px-3 font-mono text-[11px] font-medium text-muted hover:text-accent disabled:opacity-50"
          disabled={startHeld}
          onClick={() => onStartCampaign(benchmark.benchmarkId)}
        >
          Start A Campaign
        </button>
      ) : null}
      {mayShare || mayDelete ? (
        <span className="absolute right-1.5 top-1.5">
          <RowMenu
            label={`Actions for ${benchmark.name}`}
            disabled={removal.busy || removal.preview !== null}
            items={[
              ...(mayShare ? [{ label: "Share…", onSelect: () => setSharing(true) }] : []),
              ...(mayDelete ? [{ label: "Delete…", tone: "danger" as const, onSelect: () => void removal.start() }] : []),
            ]}
          />
        </span>
      ) : null}
      {sharing && mayShare ? (
        <BenchmarkSharing benchmarkId={benchmark.benchmarkId} userId={identity.userId} onClose={() => setSharing(false)} />
      ) : null}
      {removal.preview ? (
        <BenchmarkDeleteConfirm
          preview={removal.preview}
          busy={removal.busy}
          onDelete={() =>
            void removal.confirm().then((note) => {
              if (note) onLeftover(note);
            })
          }
          onKeep={removal.keep}
        />
      ) : null}
      {/* Review note (PR 890): this note and the list's leftover never show together: the list
          renders a leftover only for an id no longer listed, and this card renders only while
          listed, so an archived benchmark's note moves from here to the list when it drops out. */}
      {removal.note ? (
        <span role="status" className="font-mono text-[11px] text-muted">
          {removal.note}
        </span>
      ) : null}
      {removal.error ? (
        <span role="alert" className="font-mono text-[11px] text-err">
          {removal.error}
        </span>
      ) : null}
    </li>
  );
}
