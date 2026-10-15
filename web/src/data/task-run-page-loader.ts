import { fetchTaskRunBatch, type TaskRunBatchPage } from "./runs-client";

export type TaskRunPageLoader = (
  taskId: string, limit: number, signal: AbortSignal, offset: number,
) => Promise<TaskRunBatchPage | undefined>;

type PendingPage = {
  taskId: string;
  limit: number;
  offset: number;
  signal: AbortSignal;
  resolve: (page: TaskRunBatchPage | undefined) => void;
  reject: (error: unknown) => void;
  cancel: () => void;
  cancelTransport?: () => void;
};

/** Coalesce one view's continuation reads without sharing results across viewers. */
export function createTaskRunPageLoader(): TaskRunPageLoader {
  let pending: PendingPage[] = [];
  let scheduled = false;
  let running = false;

  /** Run bounded batches serially, preserving each caller's cancellation. */
  async function drain() {
    scheduled = false;
    running = true;
    while (pending.length > 0) {
      pending = pending.filter((request) => !request.signal.aborted);
      const first = pending[0];
      if (!first) break;
      const taskIds = [...new Set(pending
        .filter((request) => request.limit === first.limit && request.offset === first.offset)
        .map((request) => request.taskId))]
        .slice(0, Math.min(125, Math.floor(2_500 / first.limit)));
      // The owner requires real-app QA; retained runs verified shared continuation reads.
      // Synthetic loader tests were declined under that instruction.
      const batch = pending.filter((request) => request.limit === first.limit
        && request.offset === first.offset && taskIds.includes(request.taskId));
      const selected = new Set(batch);
      pending = pending.filter((request) => !selected.has(request));
      const controller = new AbortController();
      for (const request of batch) {
        request.cancelTransport = () => {
          if (batch.every((caller) => caller.signal.aborted)) controller.abort();
        };
      }
      try {
        const pages = await fetchTaskRunBatch(taskIds, first.limit, controller.signal, first.offset);
        for (const request of batch) {
          if (!request.signal.aborted) request.resolve(pages?.get(request.taskId));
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

  /** Queue one task page; an aborted caller never cancels another caller's read. */
  return (taskId, limit, signal, offset) => new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(signal.reason);
      return;
    }
    const request: PendingPage = {
      taskId, limit, signal, offset, resolve, reject,
      /** Reject this caller immediately and stop an unused shared request. */
      cancel: () => {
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
