"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import {
  fetchTrialRetryState,
  retryTrialGrading,
  type TrialRetryState,
} from "@/data/trial-stream";

/** Lets a viewer re-run grading for one trial and shows where that stands. */
export function TrialGradingRetryControl({
  trialId,
  devUserId,
}: {
  trialId: string;
  devUserId: string;
}) {
  const queryClient = useQueryClient();
  const state = useQuery({
    queryKey: ["trial", trialId, "grading-retry", devUserId],
    queryFn: () => fetchTrialRetryState(trialId),
    // Otherwise the chip is stuck on "retrying grading" until reload: no
    // refetch-on-focus is configured, and onSuccess below only invalidates
    // once (see TrialAnalysisControl for the same poll-while-pending shape).
    refetchInterval: (query) => {
      const value = query.state.data as TrialRetryState | undefined;
      return value?.replacementStatus === "pending" ||
        value?.replacementStatus === "running"
        ? 1500
        : false;
    },
  });
  const retry = useMutation({
    mutationFn: () => retryTrialGrading(trialId),
    onSuccess: async () => {
      await queryClient.invalidateQueries({
        queryKey: ["trial", trialId, "grading-retry", devUserId],
      });
    },
  });

  if (state.isError) {
    return (
      <span className="font-mono text-[10.5px] text-err">
        {state.error.message}
      </span>
    );
  }
  if (state.data?.replacementJobId) {
    const active =
      state.data.replacementStatus === "pending" ||
      state.data.replacementStatus === "running";
    return (
      <Link
        href={`/runs?q=${encodeURIComponent(state.data.replacementJobId)}`}
        className="inline-flex"
      >
        <Chip tone={active ? "accent" : state.data.replacementStatus === "succeeded" ? "ok" : "err"}>
          {active
            ? "retrying grading"
            : `grading retry ${state.data.replacementStatus ?? "unknown"}`}
        </Chip>
      </Link>
    );
  }
  if (!state.data?.retryable) {
    return state.data?.reason &&
      state.data.reason !== "trial has no retryable grading failure" ? (
      <span
        className="font-mono text-[10.5px] text-faint"
        title={state.data.reason}
      >
        grading retry unavailable
      </span>
    ) : null;
  }
  return (
    <>
      <Button disabled={retry.isPending} onClick={() => retry.mutate()}>
        {retry.isPending ? "Retrying…" : "Retry grading"}
      </Button>
      {retry.error ? (
        <span className="font-mono text-[10.5px] text-err">
          {retry.error.message}
        </span>
      ) : null}
    </>
  );
}
