import type { TaskState } from "@/contracts";

/** One behind member's progress through Update all. */
export type MemberState =
  | { readonly kind: "checking" }
  | { readonly kind: "ready"; readonly toVersion: number; readonly conflicts: readonly string[] }
  | { readonly kind: "refused"; readonly message: string }
  | { readonly kind: "saving" }
  | { readonly kind: "saved"; readonly version: number; readonly state: TaskState }
  | { readonly kind: "followed"; readonly version: number }
  | { readonly kind: "failed"; readonly message: string };

const CHECKING = { state: { kind: "checking" } } as const;
type MemberProgress = { readonly state: MemberState; readonly toVersion?: number };
type Listener = () => void;

/** Keeps each row's snapshot and the preview totals without copying or scanning other members. */
export function createForkUpdateProgress(memberCount: number) {
  const members = new Map<string, MemberProgress>();
  const listeners = new Map<string, Set<Listener>>();
  const summaryListeners = new Set<Listener>();
  let summary = { checking: memberCount, ready: 0 };

  return {
    /** Reads one stable row snapshot, including the target after saving starts. */
    get(taskId: string): MemberProgress {
      return members.get(taskId) ?? CHECKING;
    },
    /** Subscribes only the displayed row for this member. */
    subscribe(taskId: string, listener: Listener) {
      const subscribers = listeners.get(taskId) ?? new Set<Listener>();
      listeners.set(taskId, subscribers);
      subscribers.add(listener);
      return () => {
        subscribers.delete(listener);
        if (subscribers.size === 0) listeners.delete(taskId);
      };
    },
    /** Reads stable totals for the action's completion and eligibility checks. */
    getSummary() {
      return summary;
    },
    /** Subscribes the action without rerendering the member list. */
    subscribeSummary(listener: Listener) {
      summaryListeners.add(listener);
      return () => { summaryListeners.delete(listener); };
    },
    /** Replaces one member and notifies only its row and any changed totals. */
    mark(taskId: string, state: MemberState) {
      const previous: MemberProgress = members.get(taskId) ?? CHECKING;
      if (previous.state === state) return;
      members.set(taskId, {
        state,
        toVersion: state.kind === "ready" ? state.toVersion : previous.toVersion,
      });
      const checking = summary.checking + Number(state.kind === "checking") - Number(previous.state.kind === "checking");
      const ready = summary.ready + Number(state.kind === "ready") - Number(previous.state.kind === "ready");
      const summaryChanged = checking !== summary.checking || ready !== summary.ready;
      if (summaryChanged) summary = { checking, ready };
      listeners.get(taskId)?.forEach((listener) => listener());
      if (summaryChanged) summaryListeners.forEach((listener) => listener());
    },
  };
}

export type ForkUpdateProgress = ReturnType<typeof createForkUpdateProgress>;
