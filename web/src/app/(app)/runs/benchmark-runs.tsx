"use client";

import { DERIVED_CORPUS_ID } from "@/data/dataset-client";
import { useIdentity } from "@/lib/identity";

import { RunsActivity } from "./runs-activity";
import { RunGroupsTable } from "./run-groups-table";
import { RunsTable } from "./runs-table";

export function BenchmarkRuns({
  datasetId,
  initialGroupId,
}: {
  datasetId: string;
  initialGroupId?: string;
}) {
  const { identity } = useIdentity();
  const scope =
    datasetId === DERIVED_CORPUS_ID
      ? ({ grouped: false } as const)
      : ({ dataset: datasetId, grouped: false } as const);

  return (
    <div>
      {datasetId === DERIVED_CORPUS_ID ? null : (
        <RunGroupsTable
          devUserId={identity.userId}
          datasetId={datasetId}
          initialGroupId={initialGroupId}
        />
      )}
      <RunsActivity devUserId={identity.userId} scope={scope} />
      <RunsTable devUserId={identity.userId} scope={scope} title="individual runs" />
    </div>
  );
}
