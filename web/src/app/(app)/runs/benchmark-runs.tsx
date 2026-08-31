"use client";

import { DERIVED_CORPUS_ID } from "@/data/dataset-client";
import { useIdentity } from "@/lib/identity";

import { RunsActivity } from "./runs-activity";
import { BenchmarkRunLauncher } from "./benchmark-run-launcher";
import { RunGroupsTable } from "./run-groups-table";
import { RunsTable } from "./runs-table";

/**
 * One benchmark's runs — the live view that replaced its Results tab.
 *
 * "Benchmark Results tab: replaced immediately by the live Runs view;
 * snapshot leaderboard retires" (principal ruling 6, 2026-08-27). The tab it
 * replaces read the bundled trial snapshot, so it could only ever show the 14
 * trials that shipped in the bundle and never a run from tonight. This is the
 * same two surfaces as `/runs`, scoped by the server to this dataset.
 *
 * The scope is passed as a *server* filter rather than by filtering rows the
 * client already holds, so the count beside the table is this benchmark's own
 * total rather than the size of a client-side slice.
 */
export function BenchmarkRuns({ datasetId }: { datasetId: string }) {
  const { identity } = useIdentity();
  /* The derived-corpus sentinel ("benchmark") is not a dataset UUID — sending
     it as a server filter 422'd the whole tab (Devin, PR 102). The derived
     corpus IS the whole visible corpus, so its scope is simply unscoped. */
  const scope =
    datasetId === DERIVED_CORPUS_ID
      ? ({ grouped: false } as const)
      : ({ dataset: datasetId, grouped: false } as const);

  return (
    <div>
      {datasetId === DERIVED_CORPUS_ID ? null : (
        <>
          <BenchmarkRunLauncher
            datasetId={datasetId}
            devUserId={identity.userId}
          />
          <RunGroupsTable devUserId={identity.userId} datasetId={datasetId} />
        </>
      )}
      <RunsActivity devUserId={identity.userId} scope={scope} />
      <RunsTable devUserId={identity.userId} scope={scope} title="individual runs" />
    </div>
  );
}
