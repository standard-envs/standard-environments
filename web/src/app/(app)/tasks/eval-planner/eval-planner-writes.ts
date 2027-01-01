"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useLayoutEffect, useRef, useState } from "react";

import { UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import { EvalPlannerConflictError, type EvalPlanDetail } from "@/data/eval-planner-client";
import { accessFailure } from "@/lib/benchmark-query";

import { artifactWriteFailure } from "../eval-artifact-write";

/** One key per owner and draft, shared by reads and write receipts. */
export function plannerKeys(userId: string) {
  const all = ["eval-planner", userId] as const;
  return { all, list: [...all, "list"], draft: (plan: string | null) => [...all, "draft", plan] };
}

/** A receipt that is not the version right after the one this write was sent against. */
export class UnexpectedVersionError extends Error {
  /** Keep the version the reply named, so a page can wait until it reads it. */
  constructor(readonly version: number) {
    super("The reply names an unexpected version.");
  }
}

/** Whether a refusal named a newer version than this one, even if that version could not be read yet. */
export function outdated(error: unknown, version: number): boolean {
  if (error instanceof EvalPlannerConflictError) return (error.conflict.version ?? 0) > version;
  return error instanceof UnexpectedVersionError && error.version > version;
}

/** Show a service refusal without leaking a transport or parsing error. */
export function failureMessage(error: unknown): string {
  if (error instanceof DatasetRequestError && error.status < 500) return error.message;
  return UNAVAILABLE;
}

/** A lost reply, server failure or unreadable success may follow a committed write. */
export function uncertain(error: unknown): boolean {
  if (error instanceof UnexpectedVersionError) return false;
  return !(error instanceof DatasetRequestError) || artifactWriteFailure(error).recovery === "retry";
}

/** Say what happened to a draft write and which recovery keeps the owner's edits. */
export function plannerWriteFailure(error: unknown): { message: string; recovery?: "retry" | "reload" } {
  if (error instanceof EvalPlannerConflictError) {
    switch (error.conflict.error) {
      case "newer_version":
        return { message: "This draft has a newer version. Reload it to review your changes.", recovery: "reload" };
      case "different_form":
        return { message: "This request was already used for another change. Reload the draft and review it.", recovery: "reload" };
      default:
        return { message: error.message };
    }
  }
  if (error instanceof UnexpectedVersionError) {
    return { message: "This draft changed while it was being saved. Reload it to review your changes.", recovery: "reload" };
  }
  if (!uncertain(error)) return { message: failureMessage(error) };
  const answered = error instanceof DatasetRequestError || error instanceof TypeError;
  return { message: answered ? UNAVAILABLE : "Could not confirm this change. Retry to recover the result.", recovery: "retry" };
}

/** Name one press: a retry sends this same request, a changed intent makes a new one. */
export function newPress(version: number) {
  return { request_id: crypto.randomUUID(), expected_version: version };
}

/** Refuse a receipt for another draft before it reaches the cache. */
export function receiptFor(plan: string, receipt: EvalPlanDetail): EvalPlanDetail {
  if (receipt.plan.id !== plan) throw new Error("The reply names another draft.");
  return receipt;
}

/** No valid plan ID is empty. Blank and scanned drafts share this create lock. */
export const CREATE = "";

export type DraftWrites = ReturnType<typeof useDraftWrites>;

/** Hold one write or reload per draft and put its receipt where the owner's reads look. */
export function useDraftWrites(userId: string) {
  const client = useQueryClient();
  const keys = plannerKeys(userId);
  const active = useRef(false);
  useLayoutEffect(() => {
    active.current = true;
    return () => { active.current = false; };
  }, []);
  const held = useRef(new Map<string, string>());
  const [pending, setPending] = useState<ReadonlyMap<string, string>>(new Map());

  /** Take the draft before the first await, so a second press in the same tick is refused. */
  function claim(plan: string, action: string): boolean {
    if (held.current.has(plan)) return false;
    held.current.set(plan, action);
    setPending(new Map(held.current));
    return true;
  }

  /** Let the next write take the draft. */
  function release(plan: string) {
    held.current.delete(plan);
    setPending(new Map(held.current));
  }

  /** Show a receipt unless the draft was removed, refused or already read at a newer version. */
  function install(receipt: EvalPlanDetail, creating = false) {
    if (!active.current) return;
    void client.invalidateQueries({ queryKey: keys.list });
    const key = keys.draft(receipt.plan.id);
    // Read before the cancel below, which leaves the query idle at once.
    const state = client.getQueryState(key);
    if (accessFailure(state?.error)) return;
    void client.cancelQueries({ queryKey: key, exact: true });
    client.setQueryData<EvalPlanDetail | null>(key, (current) =>
      (creating && current === undefined) || (current && current.version <= receipt.version) ? receipt : current,
    );
    // The read cancelled here may have been for a version newer than this receipt.
    if (state && state.fetchStatus !== "idle") void client.invalidateQueries({ queryKey: key, exact: true });
  }

  /** Read the draft once after a failed write, which may have committed or lost access. */
  function refresh(plan: string) {
    if (!active.current) return;
    if (plan !== CREATE) void client.invalidateQueries({ queryKey: keys.draft(plan), exact: true });
    void client.invalidateQueries({ queryKey: keys.list });
  }

  return { pending, claim, release, install, refresh, active };
}
