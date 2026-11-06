"use client";

import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";

import {
  useCustomBenchmarks,
  customBenchmarkKeys,
} from "@/data/custom-benchmarks-hooks";
import { fetchTaskRuns } from "@/data/dataset-client";
import { queryKeys } from "@/data/hooks";
import { displayModelName } from "@/lib/self-hosted";
import {
  appendGeneratedTask,
  fetchSkillSharingRequests,
  requestSkillSharing,
  withdrawSkillSharing,
} from "@/data/skill2env-client";

/** Adds an exact owned task version to a benchmark or requests explicitly selected trial sharing. */
export function Skill2EnvTaskActions({
  taskId,
  digest,
  name,
  userId,
  canWrite,
}: {
  taskId: string;
  digest: string;
  name: string;
  userId: string;
  canWrite: boolean;
}) {
  const client = useQueryClient();
  const benchmarks = useCustomBenchmarks(userId);
  const [benchmarkId, setBenchmarkId] = useState("");
  const [sharingOpen, setSharingOpen] = useState(false);
  const [includeTrials, setIncludeTrials] = useState(false);
  const identity = JSON.stringify([userId, taskId, digest]);
  const [selection, setSelection] = useState({ identity, ids: [] as string[] });
  const trialIds = selection.identity === identity ? selection.ids : [];
  /** Keeps selection scoped to the exact owner and task version. */
  function setTrialIds(update: (ids: string[]) => string[]) {
    setSelection((current) => ({
      identity,
      ids: update(current.identity === identity ? current.ids : []),
    }));
  }
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const requests = useQuery({
    queryKey: queryKeys.skill2envSharingRequests(userId, taskId),
    queryFn: ({ signal }) => fetchSkillSharingRequests(taskId, signal),
    enabled: canWrite,
  });
  const pendingRequest = requests.data?.find(
    (request) => request.status === "pending",
  );
  const runs = useInfiniteQuery({
    queryKey: queryKeys.skill2envSharingTrials(userId, taskId, digest),
    initialPageParam: 0,
    queryFn: ({ signal, pageParam }) =>
      fetchTaskRuns(taskId, digest, signal, { offset: pageParam }),
    getNextPageParam: (page) => {
      const next = page.offset + page.limit;
      return next < page.total ? next : undefined;
    },
    enabled: sharingOpen && includeTrials && !!taskId,
  });
  const completedTrials = [
    ...new Map(
      runs.data?.pages
        .flatMap((page) => page.items)
        .filter((run) => run.finishedAt && run.source === "api")
        .map((run) => [run.trialId, run]),
    ).values(),
  ];
  const retained = !!taskId && !!digest;
  /** Applies one owner action and reports its actual API outcome. */
  async function act(kind: "append" | "share" | "withdraw") {
    if (busy) return;
    setBusy(true);
    setNotice(null);
    setError(null);
    try {
      if (kind === "append") {
        await appendGeneratedTask(benchmarkId, {
          task_id: taskId,
          task_digest: digest,
        });
        await client.invalidateQueries({
          queryKey: customBenchmarkKeys.all(userId),
        });
        setNotice("Added to benchmark.");
      } else if (kind === "withdraw") {
        await withdrawSkillSharing(pendingRequest!.request_id);
        await requests.refetch();
        setNotice(
          "Sharing request withdrawn. The task and its trials remain private.",
        );
      } else {
        const request = await requestSkillSharing(
          taskId,
          includeTrials ? trialIds : [],
        );
        client.setQueryData(
          queryKeys.skill2envSharingRequests(userId, taskId),
          [...(requests.data ?? []), request],
        );
        setNotice(
          "Sharing requested. This task remains private pending review.",
        );
        setSharingOpen(false);
      }
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Request failed.");
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="grid gap-2 rounded-lg bg-elev/40 p-3">
      {retained ? (
        <>
          <div className="flex flex-wrap gap-2 text-[12px]">
            <Link className="button-secondary" href={`/tasks/${taskId}`}>
              Open task
            </Link>
            <Link className="button-secondary" href={`/tasks/${taskId}`}>
              Run standalone
            </Link>
            {canWrite ? (
              <button
                className="button-secondary"
                disabled={
                  busy ||
                  requests.isPending ||
                  !!requests.error ||
                  !!pendingRequest
                }
                onClick={() => setSharingOpen(!sharingOpen)}
              >
                Request sharing
              </button>
            ) : null}
          </div>
          {pendingRequest ? (
            <div className="flex flex-wrap items-center gap-2 text-[12px]">
              <span>
                Sharing review pending ·{" "}
                {pendingRequest.selected_trial_ids.length} selected trials
              </span>
              <button
                className="button-secondary"
                disabled={busy}
                onClick={() => void act("withdraw")}
              >
                Withdraw sharing request
              </button>
            </div>
          ) : null}
          {requests.error ? (
            <p role="alert" className="text-[12px] text-danger">
              Could not load sharing requests.{" "}
              <button
                className="underline"
                onClick={() => void requests.refetch()}
              >
                Retry sharing requests
              </button>
            </p>
          ) : null}
          {benchmarks.error ? (
            <p role="alert" className="text-[12px] text-danger">
              Could not load your benchmarks.{" "}
              <button
                className="underline"
                onClick={() => void benchmarks.refetch()}
              >
                Retry benchmarks
              </button>
            </p>
          ) : null}
          {canWrite ? (
            <div className="flex flex-wrap gap-2">
              <select
                aria-label={`Benchmark for ${name}`}
                className="input max-w-xs"
                value={benchmarkId}
                disabled={busy}
                onChange={(event) => setBenchmarkId(event.target.value)}
              >
                <option value="">Select your benchmark</option>
                {benchmarks.data?.filter((benchmark) => !benchmark.locked).map((benchmark) => (
                  <option
                    key={benchmark.benchmarkId}
                    value={benchmark.benchmarkId}
                  >
                    {benchmark.name}
                  </option>
                ))}
              </select>
              <button
                className="button-secondary"
                disabled={busy || !benchmarkId}
                onClick={() => void act("append")}
              >
                Add to benchmark
              </button>
            </div>
          ) : null}
          {sharingOpen ? (
            <div className="grid gap-2 rounded border border-border-soft p-3 text-[12px]">
              <p>
                Request review of this exact task version. Security approval and
                publication happen separately.
              </p>
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={includeTrials}
                  onChange={(event) => {
                    setIncludeTrials(event.target.checked);
                    setTrialIds(() => []);
                  }}
                />
                Include selected completed trials
              </label>
              {includeTrials ? (
                runs.isPending ? (
                  <p>Loading trials…</p>
                ) : runs.error && !runs.data ? (
                  <p role="alert" className="text-danger">
                    Could not load trials.{" "}
                    <button
                      className="underline"
                      onClick={() => void runs.refetch()}
                    >
                      Retry trials
                    </button>
                  </p>
                ) : (
                  <>
                    <ul>
                      {completedTrials.map((run) => (
                        <li key={run.trialId}>
                          <label className="flex gap-2">
                            <input
                              type="checkbox"
                              checked={trialIds.includes(run.trialId)}
                              disabled={
                                !trialIds.includes(run.trialId) && trialIds.length >= 1000
                              }
                              onChange={(event) => {
                                const checked = event.target.checked;
                                setTrialIds((ids) =>
                                  checked
                                    ? ids.length < 1000 && !ids.includes(run.trialId)
                                      ? [...ids, run.trialId]
                                      : ids
                                    : ids.filter((id) => id !== run.trialId),
                                );
                              }}
                            />
                            {run.agent} · {displayModelName(run.model)} ·{" "}
                            {run.reward ?? "unscored"}
                          </label>
                        </li>
                      ))}
                    </ul>
                    {completedTrials.length === 0 ? (
                      <p>No completed trials for this version.</p>
                    ) : null}
                    {runs.error ? (
                      <p role="alert" className="text-danger">
                        Could not load trials.{" "}
                        <button
                          className="underline"
                          onClick={() => void (
                            runs.isFetchNextPageError
                              ? runs.fetchNextPage()
                              : runs.refetch()
                          )}
                        >
                          Retry trials
                        </button>
                      </p>
                    ) : runs.hasNextPage ? (
                      <button
                        className="button-secondary justify-self-start"
                        disabled={runs.isFetching}
                        onClick={() => void runs.fetchNextPage()}
                      >
                        {runs.isFetchingNextPage
                          ? "Loading trials…"
                          : "Load more trials"}
                      </button>
                    ) : null}
                    <p>{trialIds.length} of 1000 trials selected.</p>
                  </>
                )
              ) : (
                <p className="text-faint">All trials stay private.</p>
              )}
              <button
                className="button-primary justify-self-start"
                disabled={
                  busy ||
                  (includeTrials &&
                    (!trialIds.length || !!runs.error || runs.isPending))
                }
                onClick={() => void act("share")}
              >
                Submit sharing request
              </button>
            </div>
          ) : null}
        </>
      ) : null}
      {notice ? (
        <p role="status" className="text-[12px] text-ok">
          {notice}
        </p>
      ) : null}
      {error ? (
        <p role="alert" className="text-[12px] text-danger">
          {error}
        </p>
      ) : null}
    </div>
  );
}
