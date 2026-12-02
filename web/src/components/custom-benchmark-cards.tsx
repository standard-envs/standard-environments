"use client";

import Link from "next/link";
import { useState } from "react";

import {
  BenchmarkDeleteConfirm,
  canDeleteBenchmark,
  useBenchmarkDeletion,
} from "@/components/benchmark-delete";
import { BENCHMARK_CARD_GRID, CappedChips } from "@/components/benchmark-card-parts";
import { BenchmarkSharing, canShareBenchmark } from "@/components/benchmark-sharing";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { RowMenu } from "@/components/ui/row-menu";
import type { CustomBenchmark } from "@/data/custom-benchmarks-client";
import { useTaxonomyRegistry } from "@/data/custom-benchmarks-hooks";
import { opensCampaign } from "@/lib/campaign-target";
import { useIdentity } from "@/lib/identity";
import { cn } from "@/lib/utils";

/** Registry labels by key, so a card shows words rather than keys. */
export function useTaxonomyLabels(): (key: string) => string {
  const registry = useTaxonomyRegistry();
  const labels = new Map(
    registry.data?.axes.flatMap((axis) => axis.terms.map((term) => [term.key, term.label])),
  );
  return (key) => labels.get(key) ?? key;
}

/** Links to the caller's own, shared or Community custom benchmarks, each with its task count, its primary domain and
    capabilities as two chips and a +N, and a ⋯ menu: Share for an owner or operator until published, Delete when allowed. */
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
      <ul className={cn(BENCHMARK_CARD_GRID, "p-3")}>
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
  const tags = [
    ...benchmark.domainKeys.slice(0, 1).map((key) => ({ id: `domain:${key}`, label: label(key), tone: "taxonomy" as const })),
    ...benchmark.capabilityKeys.map((key) => ({ id: `capability:${key}`, label: label(key), tone: "taxonomy" as const })),
  ];
  return (
    <li className="relative flex flex-col gap-1">
      <div className="flex flex-1 flex-col overflow-hidden rounded-xl border border-border-soft bg-panel transition-all hover:-translate-y-px hover:border-accent/45">
      {/* STA-290 (2026-12-02): compact cards three across, so the title and description clip;
          each keeps its full text in its title. */}
      <Link
        href={`/benchmarks/custom/${benchmark.benchmarkId}`}
        className="flex flex-1 flex-col gap-1 px-3 py-2.5 pr-10 hover:bg-elev"
      >
        <span className="flex items-center gap-2">
          <span className="min-w-0 line-clamp-2 break-words text-[13px] font-medium" title={benchmark.name}>{benchmark.name}</span>
          <Chip>{benchmark.visibility === "public" ? "community" : "private"}</Chip>
        </span>
        {benchmark.visibility === "public" && benchmark.ownerName ? (
          <span className="font-mono text-[11px] text-faint">by {benchmark.ownerName}</span>
        ) : null}
        <span className="font-mono text-[11px] text-muted">
          {benchmark.taskCount} {benchmark.taskCount === 1 ? "task" : "tasks"}
        </span>
        {/* The chips name the primary domain and the capabilities; the detail header lists every domain. */}
        {tags.length ? (
          <span className="flex flex-wrap gap-1">
            <CappedChips chips={tags} />
          </span>
        ) : null}
        {benchmark.description ? (
          <span className="line-clamp-2 text-[12px] text-muted" title={benchmark.description}>{benchmark.description}</span>
        ) : null}
      </Link>
      {onStartCampaign && opensCampaign(benchmark) ? (
        <div className="border-t border-border-soft px-3 py-2">
          <Button
            type="button"
            size="sm"
            disabled={startHeld}
            onClick={() => onStartCampaign(benchmark.benchmarkId)}
          >
            Start A Campaign
          </Button>
        </div>
      ) : null}
      </div>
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
