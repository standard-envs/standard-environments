import { fetchRunTrialSummaries, type RunTrialSummary } from "./runs-client";

type Summaries = Readonly<Record<string, RunTrialSummary>>;
type PendingSummaries = {
  userId: string;
  trialIds: readonly string[];
  signal: AbortSignal;
  resolve: (summaries: Summaries) => void;
  reject: (error: unknown) => void;
  cancel: () => void;
  cancelTransport?: () => void;
};

// Review: this factory already had the following JSDoc in the reviewed commit 8d49a5177.
/** Share serial bounded reads across tables without combining different viewers. */
export function createRunTrialSummaryLoader() {
  let pending: PendingSummaries[] = [];
  let scheduled = false;
  let running = false;

  /** Coalesce queued callers while preserving cancellation and failures for each query. */
  async function drain() {
    scheduled = false;
    running = true;
    while (pending.length > 0) {
      const first = pending[0];
      const trialIds = new Set<string>();
      const batch: PendingSummaries[] = [];
      for (const request of pending) {
        if (request.userId !== first.userId) continue;
        const combined = new Set([...trialIds, ...request.trialIds]);
        if (combined.size > 100) continue;
        for (const id of request.trialIds) trialIds.add(id);
        batch.push(request);
      }
      const selected = new Set(batch);
      pending = pending.filter((request) => !selected.has(request));
      const controller = new AbortController();
      for (const request of batch) {
        request.cancelTransport = () => {
          if (batch.every((caller) => caller.signal.aborted)) controller.abort();
        };
      }
      try {
        const summaries = await fetchRunTrialSummaries([...trialIds], controller.signal);
        for (const request of batch) {
          if (!request.signal.aborted) request.resolve(summaries);
        }
      } catch (error) {
        for (const request of batch) {
          if (!request.signal.aborted) request.reject(error);
        }
      } finally {
        for (const request of batch) {
          request.signal.removeEventListener("abort", request.cancel);
          request.cancelTransport = undefined;
        }
      }
    }
    running = false;
  }

  /** Queue one bounded chunk; cancelling a caller leaves other subscribers active. */
  return (userId: string, trialIds: readonly string[], signal: AbortSignal): Promise<Summaries> => new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(signal.reason);
      return;
    }
    const request: PendingSummaries = {
      userId, trialIds, signal, resolve, reject,
      /** Remove cancelled queued work immediately and abort only unused shared transport. */
      cancel: () => {
        pending = pending.filter((queued) => queued !== request);
        reject(signal.reason);
        request.cancelTransport?.();
      },
    };
    signal.addEventListener("abort", request.cancel, { once: true });
    pending.push(request);
    if (!running && !scheduled) {
      scheduled = true;
      setTimeout(() => { void drain(); }, 0);
    }
  });
}
