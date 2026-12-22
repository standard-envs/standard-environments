import type { QueryClient } from "@tanstack/react-query";
import { z } from "zod";
import { fetchAnalyses, type Analysis, type AnalysisTarget } from "./analyses-client";
import { DatasetRequestError } from "./dataset-client";

type Jobs = Extract<AnalysisTarget, { kind: "jobs" }>;
type Read = {
  target: Jobs;
  signal: AbortSignal;
  resolve: (rows: Analysis[] | PromiseLike<Analysis[]>) => void;
  reject: (error: unknown) => void;
};

const pending = new WeakMap<QueryClient, Map<string, Read[]>>();
const uuid = z.uuid();

/** Keep separate query keys while sharing one jobs history read for rows opened together. */
export function loadAnalysisHistory(
  client: QueryClient, userId: string | undefined, target: AnalysisTarget, signal: AbortSignal,
): Promise<Analysis[]> {
  if (signal.aborted) return Promise.reject(signal.reason);
  if (!userId || target.kind !== "jobs" || !target.jobIds.length
    || !target.jobIds.every((id) => uuid.safeParse(id).success)) return fetchAnalyses(target, signal);

  const viewers = pending.get(client) ?? new Map<string, Read[]>();
  pending.set(client, viewers);
  return new Promise((resolve, reject) => {
    const reads = viewers.get(userId) ?? [];
    reads.push({ target, signal, resolve, reject });
    if (reads.length > 1) return;
    viewers.set(userId, reads);
    queueMicrotask(/** A later refresh must start a new read, even while this one is in flight. */ () => {
      viewers.delete(userId);
      void readTogether(reads);
    });
  });
}

/** A report belongs to each history whose jobs it intersects, in the server's newest-first order. */
async function readTogether(reads: Read[]) {
  const active = reads.filter(({ signal, reject }) => {
    if (signal.aborted) reject(signal.reason);
    return !signal.aborted;
  });
  if (active.length <= 1) {
    const only = active[0];
    if (only) only.resolve(fetchAnalyses(only.target, only.signal));
    return;
  }

  const controller = new AbortController();
  const listeners = active.map(({ signal, reject }) => {
    /** Cancelling one row leaves the other readers' transport intact. */
    function cancel() {
      reject(signal.reason);
      if (active.every((read) => read.signal.aborted)) controller.abort();
    }
    signal.addEventListener("abort", cancel, { once: true });
    return () => signal.removeEventListener("abort", cancel);
  });
  try {
    const jobIds = [...new Set(active.flatMap(({ target }) => target.jobIds))];
    const rows = await fetchAnalyses({ kind: "jobs", jobIds }, controller.signal);
    for (const { target, resolve, signal } of active) {
      if (signal.aborted) continue;
      const ids = new Set(target.jobIds.map((id) => id.toLowerCase()));
      resolve(rows.filter((row) => row.jobIds.some((id) => ids.has(id.toLowerCase()))));
    }
  } catch (error) {
    // A denied job, oversized union or malformed report must not hide unrelated histories.
    const separate = error instanceof z.ZodError || (
      error instanceof DatasetRequestError && [400, 403, 404, 413, 422].includes(error.status)
    );
    for (const { target, signal, resolve, reject } of active) {
      if (signal.aborted) continue;
      if (separate) resolve(fetchAnalyses(target, signal));
      else reject(error);
    }
  } finally {
    for (const remove of listeners) remove();
  }
}
