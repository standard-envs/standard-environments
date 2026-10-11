"use client";

import { DERIVED_CORPUS_ID } from "@/data/dataset-client";
import type { BenchmarkSource } from "@/data/run-groups-client";
import type { RunQuery } from "@/data/runs-client";
import { useIdentity } from "@/lib/identity";

import { RunsActivity } from "./runs-activity";
import { RunGroupsTable } from "./run-groups-table";
import { RunsTable } from "./runs-table";

export function BenchmarkRuns({
  source,
  initialGroupId,
}: {
  source: BenchmarkSource;
  initialGroupId?: string;
}) {
  const { identity } = useIdentity();
  const derived = source.kind === "dataset" && source.id === DERIVED_CORPUS_ID;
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
      <RunsActivity devUserId={identity.userId} scope={scope} />
      <RunsTable devUserId={identity.userId} scope={scope} title="individual runs" />
    </div>
  );
}
