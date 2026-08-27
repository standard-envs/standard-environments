"use client";

import { useIdentity } from "@/lib/identity";

import { RunsActivity } from "./runs-activity";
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
  const scope = { dataset: datasetId } as const;

  return (
    <div>
      <RunsActivity devUserId={identity.userId} scope={scope} />
      <RunsTable devUserId={identity.userId} scope={scope} title="runs" />
    </div>
  );
}
