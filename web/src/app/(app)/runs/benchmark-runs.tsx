"use client";

import { DERIVED_CORPUS_ID } from "@/data/dataset-client";
import type { BenchmarkSource } from "@/data/run-groups-client";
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
  // Individual runs are filtered by publication membership; a custom benchmark has none.
  if (source.kind === "custom") {
    return (
      <RunGroupsTable
        devUserId={identity.userId}
        source={source}
        initialGroupId={initialGroupId}
      />
    );
  }
  const derived = source.id === DERIVED_CORPUS_ID;
  const scope = derived
    ? ({ grouped: false } as const)
    : ({ dataset: source.id, grouped: false } as const);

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
