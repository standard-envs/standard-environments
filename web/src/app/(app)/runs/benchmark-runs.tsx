"use client";

import { DERIVED_CORPUS_ID } from "@/data/dataset-client";
import type { BenchmarkSource } from "@/data/run-groups-client";
import type { RunQuery } from "@/data/runs-client";
import { useIdentity } from "@/lib/identity";
import { mayOpenRuns } from "@/lib/nav";

import { RunGroupsTable } from "./run-groups-table";
import { RunsLists } from "./runs-lists";

/** A benchmark's Runs tab: its run groups and the individual runs of its scope. */
export function BenchmarkRuns({
  source,
  initialGroupId,
}: {
  source: BenchmarkSource;
  initialGroupId?: string;
}) {
  const { identity, capabilities } = useIdentity();
  const derived = source.kind === "dataset" && source.id === DERIVED_CORPUS_ID;
  // The derived corpus names no benchmark, so its runs are the all-runs list that only an admin may read (STA-450).
  if (derived && !mayOpenRuns(identity, capabilities)) return null;
  // A custom benchmark lists every run of its members, group children included.
  const scope: RunQuery =
    source.kind === "custom"
      ? { customBenchmark: source.id }
      : derived
        ? { grouped: false }
        : { dataset: source.id, grouped: false };

  return (
    <div>
      {derived ? null : (
        <RunGroupsTable
          devUserId={identity.userId}
          source={source}
          initialGroupId={initialGroupId}
        />
      )}
      <RunsLists devUserId={identity.userId} scope={scope} title="individual runs" />
    </div>
  );
}
