"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useMemo, useState } from "react";

import { BenchmarkSectionSwitch, type BenchmarkSection } from "@/components/benchmark-sections";
import { CampaignRangeFields } from "@/components/campaign-board/range-fields";
import { Button } from "@/components/ui/button";
import { CampaignDuplicateError, CampaignRangeError, launchCampaignRange } from "@/data/campaigns-client";
import { campaignKeys } from "@/data/campaigns-hooks";
import { useCommunityBenchmarks } from "@/data/custom-benchmarks-hooks";
import { DERIVED_CORPUS_ID, type DatasetSummary } from "@/data/dataset-client";
import {
  customBenchmarkSource,
  datasetSource,
  sourceKey,
  type SubmitRunGroupInput,
} from "@/data/run-groups-client";
import { prettyBenchmarkName } from "@/lib/benchmark-name";
import { OWN_ROUTE_NOTE, PLEDGE_NOTE, PUBLIC_NAME_NOTE, RUN_NOW_NOTE } from "@/lib/campaign-copy";
import { FIRST_RANGE, nextOpenRange, type CampaignRange } from "@/lib/campaign-range";
import { opensCampaign } from "@/lib/campaign-target";

import { BenchmarkRunLauncher } from "../runs/benchmark-run-launcher";

/** No campaign exists yet, so every task is open. */
const NOTHING_HELD: readonly { ordinal: number; state: string }[] = [];

/** One benchmark the picker lists, from either section. */
interface StartOption {
  readonly id: string;
  readonly label: string;
  readonly taskCount: number;
}

/** The Library benchmarks a campaign can start on: every listed one but a derived corpus. */
export function startableBenchmarks(rows: readonly DatasetSummary[] | undefined): DatasetSummary[] {
  return rows?.filter((row) => !row.derived && row.id !== DERIVED_CORPUS_ID) ?? [];
}

/** Picks a Library or Community benchmark and launches the starter's range as a new campaign. */
export function CampaignStart({
  benchmarks,
  devUserId,
  initialSection,
  initialId,
  onClose,
  launching,
  onLaunchingChange,
}: {
  /** The Library side's benchmarks; the Community side reads its own list. */
  benchmarks: readonly DatasetSummary[];
  devUserId: string;
  initialSection: BenchmarkSection;
  initialId: string;
  onClose: () => void;
  /** A launch is in flight: the screen holds it, because its cards can remount this form. */
  launching: boolean;
  onLaunchingChange: (launching: boolean) => void;
}) {
  const router = useRouter();
  const queryClient = useQueryClient();
  const community = useCommunityBenchmarks(devUserId);
  const [section, setSection] = useState<BenchmarkSection>(initialSection);
  const [benchmarkId, setBenchmarkId] = useState(initialId);
  const library = useMemo<StartOption[]>(
    () => benchmarks.map((row) => ({ id: row.id, label: prettyBenchmarkName(row), taskCount: row.taskCount })),
    [benchmarks],
  );
  const published = useMemo<StartOption[]>(
    () =>
      (community.data ?? [])
        .filter(opensCampaign)
        .map((row) => ({ id: row.benchmarkId, label: row.name, taskCount: row.taskCount })),
    [community.data],
  );
  const listing = section === "library" ? library : published;
  const listed = listing.find((row) => row.id === benchmarkId);
  // The Library list follows the page's filters, so a pick and its launcher outlive a filter that drops it;
  // a Community pick leaves its unfiltered list only when it closes, so it goes too.
  const [kept, setKept] = useState(listed);
  if (listed && listed !== kept) setKept(listed);
  const benchmark = listed ?? (section === "library" && kept?.id === benchmarkId ? kept : undefined);
  const options = listed || !benchmark ? listing : [benchmark, ...listing];
  const taskTotal = benchmark?.taskCount ?? 0;
  const source = section === "library" ? datasetSource(benchmarkId) : customBenchmarkSource(benchmarkId);
  const [picked, setPicked] = useState<CampaignRange | null>(null);
  const [stopped, setStopped] = useState<CampaignRangeError | null>(null);
  const [runNow, setRunNow] = useState(false);
  // Review finding shown invalid: no dataset in production holds zero tasks (0 of 313 on
  // Oct 31), so this fallback never prices a task that does not exist.
  const range = picked ?? nextOpenRange(NOTHING_HELD, taskTotal, FIRST_RANGE) ?? { first: 1, last: 1 };
  const communityFailed = section === "community" && community.error !== null && !community.data;
  const communityNote =
    section !== "community" || communityFailed
      ? null
      : community.isPending
        ? "Loading Community benchmarks…"
        : published.length === 0
          ? "No Community benchmark is open for you to run yet."
          : null;

  /** Choose another benchmark and reset the range and any refusal. */
  function choose(next: string) {
    setBenchmarkId(next);
    setPicked(null);
    setStopped(null);
  }

  /** Launch the range; a duplicate lands on the live campaign, and a part-way stop says why. */
  async function submit(run: SubmitRunGroupInput["run"], key: string) {
    try {
      const { campaignId } = await launchCampaignRange({
        target: { source },
        fromOrdinal: range.first - 1,
        toOrdinal: range.last - 1,
        idempotencyKey: key,
        run,
        ...(runNow ? { runImmediately: true } : {}),
      });
      await queryClient.invalidateQueries({ queryKey: campaignKeys.all(devUserId) });
      router.push(`/campaigns/${campaignId}`);
    } catch (cause) {
      // Review finding shown invalid: a second click before this lands starts nothing. A
      // setup holds one live campaign, so it arrives here as a duplicate of the first.
      if (cause instanceof CampaignDuplicateError) {
        router.push(`/campaigns/${cause.campaignId}?duplicate=${cause.differences.join(",")}`);
      } else if (cause instanceof CampaignRangeError) {
        await queryClient.invalidateQueries({ queryKey: campaignKeys.all(devUserId) });
        setStopped(cause);
      } else {
        throw cause;
      }
    }
  }

  return (
    <section aria-label="Start A Campaign" className="mt-4 rounded-lg border border-border-soft bg-panel p-4">
      <div className="mb-3 flex items-baseline justify-between gap-3">
        <h2 className="section-label">Start A Campaign</h2>
        <Button type="button" variant="ghost" size="sm" disabled={launching} onClick={onClose}>Close</Button>
      </div>
      <p className="mb-3 max-w-2xl text-[13px] leading-relaxed text-muted">
        A campaign splits one Library or Community benchmark across everyone who joins. Each person runs a
        range of tasks on their own API key or sign-in, and the finished campaign goes on the benchmark&apos;s
        leaderboard.
      </p>
      <fieldset disabled={launching} className="contents">
        <div className="mb-3">
          <BenchmarkSectionSwitch
            current={section}
            disabled={launching}
            onChange={(next) => {
              if (next === section) return;
              setSection(next);
              choose("");
            }}
          />
        </div>
        <label className="mb-3 grid max-w-md gap-1 font-mono text-[10.5px] text-faint">
          Benchmark
          <select
            className="input"
            value={benchmarkId}
            disabled={section === "community" && !community.data}
            onChange={(event) => choose(event.target.value)}
          >
            <option value="">Choose a benchmark…</option>
            {options.map((row) => (
              <option key={row.id} value={row.id}>{row.label} · {row.taskCount} tasks</option>
            ))}
          </select>
        </label>
        {communityNote ? <p className="mb-3 font-mono text-[11px] text-faint">{communityNote}</p> : null}
        {communityFailed ? (
          <p role="alert" className="mb-3 font-mono text-[11px] text-err">
            {community.error?.message}{" "}
            <button type="button" className="underline" onClick={() => void community.refetch()}>Retry</button>
          </p>
        ) : null}
        {benchmark ? (
          <>
            <CampaignRangeFields range={range} taskTotal={taskTotal} tiles={NOTHING_HELD} onChange={setPicked} />
            <label className="mt-3 flex items-center gap-2 font-mono text-[11px] text-muted">
              <input type="checkbox" checked={runNow} onChange={(event) => setRunNow(event.target.checked)} />
              Run immediately
            </label>
          </>
        ) : null}
      </fieldset>
      {stopped ? (
        <p role="alert" className="mt-4 font-mono text-[11.5px] text-err">
          {stopped.message}{" "}
          <Link href={`/campaigns/${stopped.campaignId}`} className="text-accent hover:underline">Open the campaign</Link>
        </p>
      ) : benchmark ? (
        <div className="mt-4">
          <BenchmarkRunLauncher
            key={sourceKey(source)}
            source={source}
            devUserId={devUserId}
            taskSelection={{ mode: "all" }}
            selectedTaskCount={range.last - range.first + 1}
            totalTaskCount={taskTotal}
            resultKey={`${range.first}-${range.last}`}
            onLaunchingChange={onLaunchingChange}
            campaign={{
              setup: null,
              action: "Start campaign",
              intent: `start:${sourceKey(source)}:${range.first}-${range.last}:${runNow ? "now" : "fill"}`,
              notice: `${runNow ? RUN_NOW_NOTE : PLEDGE_NOTE} ${OWN_ROUTE_NOTE} ${PUBLIC_NAME_NOTE}`,
              submit,
            }}
          />
        </div>
      ) : null}
    </section>
  );
}
