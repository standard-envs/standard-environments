"use client";

import { useState } from "react";

import { EvalPlannerConflictError, recordEvalPlanCheck, type EvalPlanDetail, type RecordEvalPlanCheckInput } from "@/data/eval-planner-client";

import { newPress, plannerWriteFailure, receiptFor, uncertain, UnexpectedVersionError, type DraftWrites } from "./eval-planner-writes";

type Failure = { error: unknown; body: RecordEvalPlanCheckInput };

/** Record one check under the same draft lock as scope and conversion writes. */
export function useSeedChecks(plan: string, version?: number, writes?: DraftWrites, reload?: (plan: string) => Promise<EvalPlanDetail | undefined>) {
  const [failure, setFailure] = useState<Failure>();
  const [reloading, setReloading] = useState(false);
  const recovery = failure && plannerWriteFailure(failure.error);
  const enabled = version !== undefined && writes !== undefined;
  const busy = !enabled || reloading || !!writes?.pending.has(plan) || !!failure;

  /** Send a new request or repeat the exact unanswered request. */
  async function send(body: RecordEvalPlanCheckInput) {
    if (!writes || !writes.claim(plan, "check")) return;
    setFailure(undefined);
    try {
      const receipt = receiptFor(plan, await recordEvalPlanCheck(plan, body));
      if (receipt.version !== body.expected_version + 1) throw new UnexpectedVersionError(receipt.version);
      writes.install(receipt);
    } catch (error) {
      if (writes.active.current) setFailure({ error, body });
      writes.refresh(plan);
    } finally {
      writes.release(plan);
    }
  }

  /** Switch verified and pending without changing the stored note. */
  function toggle(id: string, verified: boolean) {
    if (busy || version === undefined || !id) return;
    void send({ ...newPress(version), id, status: verified ? "pending" : "verified" });
  }

  /** Retry a lost reply using its original request and version. */
  function retry() {
    if (failure && uncertain(failure.error)) void send(failure.body);
  }

  /** Read the current draft before allowing another check change. */
  async function reloadLatest() {
    if (!reload) return;
    setReloading(true);
    try {
      const latest = await reload(plan);
      const required = failure?.error instanceof EvalPlannerConflictError && failure.error.conflict.error === "newer_version"
        ? failure.error.conflict.version ?? (failure.body.expected_version + 1)
        : failure?.error instanceof UnexpectedVersionError ? failure.error.version : undefined;
      if (latest && latest.plan.id === plan && (required === undefined || latest.version >= required)) setFailure(undefined);
    } finally {
      setReloading(false);
    }
  }

  /** Clear a definite refusal before another choice. */
  function dismiss() {
    setFailure(undefined);
  }

  return { busy, toggle, failure: recovery, retry, reloadLatest, dismiss, canReload: !!reload, reloading };
}
