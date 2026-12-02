"use client";

import { useEffect, useMemo, useRef, useState } from "react";

import { BenchmarkSections } from "@/components/benchmark-sections";
import { CustomBenchmarkCards } from "@/components/custom-benchmark-cards";
import { Button } from "@/components/ui/button";
import { WorkspaceHeader } from "@/components/workspace-header";
import { isCommunitySearchTooLong } from "@/data/community-search";
import type { CommunityFilters } from "@/data/custom-benchmarks-client";
import { useCommunityBenchmarks, useTaxonomyRegistry } from "@/data/custom-benchmarks-hooks";
import { useDatasets } from "@/data/hooks";
import { useIdentity } from "@/lib/identity";
import { queryView, useMarkContent } from "@/lib/page-reads";

import { CampaignStart, startableBenchmarks } from "../campaign-start";

const controlClass = "w-full rounded-md border border-border bg-surface px-3 py-2 text-sm text-text focus:outline-2 focus:outline-accent";

/** Community Benchmarks: the custom benchmarks an admin published, open to every
    signed-in account to read, run and fork. */
export function CommunityIndex() {
  const { identity } = useIdentity();
  const [draft, setDraft] = useState("");
  const [filters, setFilters] = useState<CommunityFilters>({});
  // The search waits for typing to pause, as the Library's does.
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => { if (timer.current) clearTimeout(timer.current); }, []);
  const benchmarks = useCommunityBenchmarks(identity.userId, filters);
  const registry = useTaxonomyRegistry();
  /** The registry's terms on one taxonomy axis; none until the registry loads. */
  const terms = (axis: string) => registry.data?.axes.find((entry) => entry.axis === axis)?.terms ?? [];
  const filtered = Boolean(filters.q?.trim() || filters.domain || filters.capability);
  const rows = benchmarks.data;
  useMarkContent(queryView(benchmarks, { keepsData: true }) === "content");
  const [startFor, setStartFor] = useState<string | null>(null);
  const [startLaunching, setStartLaunching] = useState(false);

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        title="Community Benchmarks"
        description="Custom benchmarks built on the platform and published by an admin. Open one to read its tasks and scores, run it, or fork its tasks."
        actions={
          <span className="font-mono text-[11px] text-faint">
            {rows ? `${rows.length} benchmarks${filtered ? " found" : ""}` : "—"}
          </span>
        }
      />
      <div className="mx-auto max-w-5xl p-5">
        {startFor !== null ? (
          <CommunityCampaignStart
            key={startFor}
            devUserId={identity.userId}
            initialId={startFor}
            launching={startLaunching}
            onLaunchingChange={setStartLaunching}
            onClose={() => setStartFor(null)}
          />
        ) : (
          <div className="mt-3 flex flex-wrap items-center gap-3">
            <Button type="button" variant="primary" onClick={() => setStartFor("")}>Start A Campaign</Button>
            <BenchmarkSections current="community" />
          </div>
        )}
        <section aria-label="Filter Community benchmarks" className="mt-5 flex flex-wrap items-end gap-3">
          <label className="flex min-w-56 flex-1 flex-col gap-1 text-xs text-muted">
            Search benchmarks
            <input type="search" className={controlClass} value={draft} placeholder="Name or description"
              onChange={(event) => {
                const q = event.target.value;
                setDraft(q);
                if (timer.current) clearTimeout(timer.current);
                timer.current = setTimeout(() => setFilters((current) => ({ ...current, q })), 300);
              }} />
          </label>
          {(["domain", "capability"] as const).map((axis) => (
            <label key={axis} className="flex min-w-44 flex-1 flex-col gap-1 text-xs text-muted">
              {axis === "domain" ? "Domain" : "Capability"}
              <select className={controlClass} value={filters[axis] ?? ""} disabled={!registry.data}
                onChange={(event) => setFilters((current) => ({ ...current, [axis]: event.target.value || undefined }))}>
                <option value="">{axis === "domain" ? "All domains" : "All capabilities"}</option>
                {terms(axis).map((term) => <option key={term.key} value={term.key}>{term.label}</option>)}
              </select>
            </label>
          ))}
        </section>
        {benchmarks.error && !rows ? (
          <p role="alert" className="mt-5 font-mono text-[11.5px] text-err">
            {isCommunitySearchTooLong(benchmarks.error) ? "Shorten your search to 200 characters or fewer." : <>
              {benchmarks.error.message}{" "}
              <button type="button" className="underline" onClick={() => void benchmarks.refetch()}>Retry</button>
            </>}
          </p>
        ) : !rows ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">loading…</p>
        ) : rows.length === 0 ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">
            {filtered ? "No Community benchmarks match these filters." : "No benchmarks are published yet."}
          </p>
        ) : (
          <div className="mt-3 -mx-3">
            <CustomBenchmarkCards benchmarks={rows} onStartCampaign={setStartFor} startHeld={startLaunching} />
          </div>
        )}
      </div>
    </div>
  );
}

/** Start A Campaign opened from Community; its Library side lists every Library benchmark, read
    only while the panel is open. */
function CommunityCampaignStart({
  devUserId,
  ...panel
}: {
  devUserId: string;
  initialId: string;
  launching: boolean;
  onLaunchingChange: (launching: boolean) => void;
  onClose: () => void;
}) {
  const library = useDatasets(devUserId);
  const startable = useMemo(() => startableBenchmarks(library.data?.items), [library.data]);
  return <CampaignStart benchmarks={startable} devUserId={devUserId} initialSection="community" {...panel} />;
}
