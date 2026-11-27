"use client";

import { type QueryClient, useMutation, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { memo, type ReactNode, type RefObject, useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { createPortal } from "react-dom";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import type { BehindFork, ForkUpdatePlan, ForkUpdateSource } from "@/contracts";
import { CustomBenchmarkRequestError, fetchBehindForks, fetchForkUpdatePlan, updateFork } from "@/data/custom-benchmarks-client";
import { queryKeys } from "@/data/hooks";
import { useIdentity } from "@/lib/identity";
import { trapTab, useRestoreFocus } from "@/lib/modal-focus";
import { taskPageHref } from "@/lib/task-links";
import { useMountedRef } from "@/lib/use-mounted";

import { createForkUpdateProgress, type ForkUpdateProgress, type MemberState } from "./fork-update-progress";

const SOURCE_LABEL: Record<ForkUpdateSource, string> = {
  origin: "origin's change",
  fork: "your edit, kept",
  conflict: "both changed",
};

/** Opens a fresh update preview for the fork's owner. */
export function ForkUpdateButton({
  task,
}: {
  task: { readonly id: string; readonly contributorId?: string; readonly isFork?: boolean };
}) {
  const { capabilities, identity } = useIdentity();
  const [open, setOpen] = useState(false);
  const mayUpdate = capabilities.canWrite && task.contributorId === identity.userId;
  if (!task.isFork && !open) return null;
  return (
    <>
      {task.isFork ? (
        <Button
          size="sm"
          disabled={!mayUpdate}
          title={mayUpdate ? undefined : "Only the fork's owner with write access can update it"}
          onClick={() => setOpen(true)}
        >
          Update fork
        </Button>
      ) : null}
      {open ? <ForkUpdateDialog taskId={task.id} onClose={() => setOpen(false)} /> : null}
    </>
  );
}

/** Rereads what a saved update changes: each updated version's page, task lists, benchmark
 *  members and the behind list, run groups, and the retry state behind their Use latest version. */
function refreshAfterUpdate(queryClient: QueryClient, userId: string, taskIds: readonly string[]): void {
  for (const taskId of taskIds) {
    void queryClient.invalidateQueries({ queryKey: queryKeys.previewWorkspace(taskId, userId) });
  }
  void queryClient.invalidateQueries({ queryKey: ["tasks", userId] });
  void queryClient.invalidateQueries({ queryKey: ["custom-benchmarks", userId] });
  void queryClient.invalidateQueries({ queryKey: ["run-groups", userId] });
  void queryClient.invalidateQueries({ queryKey: ["run-group", userId] });
  void queryClient.invalidateQueries({ queryKey: ["run-group-retry-state", userId] });
}

/** A dialog over the page, on document.body: a header's backdrop blur makes it the
 *  containing block of a fixed child, so the overlay would take its size and hide rows. */
function Overlay({
  label,
  dialogRef,
  onClose,
  children,
}: {
  label: string;
  dialogRef: RefObject<HTMLElement | null>;
  onClose: () => void;
  children: ReactNode;
}) {
  return createPortal(
    <div
      role="dialog"
      aria-label={label}
      aria-modal="true"
      className="fixed inset-0 z-50 grid place-items-center bg-black/60 p-6"
      onKeyDown={(event) => {
        trapTab(event, dialogRef.current);
        if (event.key === "Escape") {
          event.stopPropagation();
          onClose();
        }
      }}
    >
      <section
        ref={dialogRef}
        tabIndex={-1}
        className="max-h-[85vh] w-full max-w-xl overflow-auto border border-border bg-panel p-5 shadow-xl outline-none"
      >
        {children}
      </section>
    </div>,
    document.body,
  );
}

type PlanState =
  | { readonly kind: "loading" }
  | { readonly kind: "current" }
  | { readonly kind: "failed"; readonly message: string }
  | { readonly kind: "ready"; readonly plan: ForkUpdatePlan };

/** Shows the files an update changes, lets the owner keep their copy of each conflict,
 *  and on Update opens the fork's new version, or calls `onSaved` when the opener stays. */
export function ForkUpdateDialog({
  taskId,
  onClose,
  onSaved,
}: {
  taskId: string;
  onClose: () => void;
  onSaved?: () => void;
}) {
  const { identity } = useIdentity();
  const queryClient = useQueryClient();
  const router = useRouter();
  const mounted = useMountedRef();
  const dialogRef = useRef<HTMLElement>(null);
  const [state, setState] = useState<PlanState>({ kind: "loading" });
  const [keep, setKeep] = useState<ReadonlySet<string>>(new Set());
  const [reads, setReads] = useState(0);
  const [followed, setFollowed] = useState<number | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    fetchForkUpdatePlan(taskId, controller.signal)
      .then((plan) => {
        setState({ kind: "ready", plan });
        // A reread plan may drop a conflict, so keep only the copies it still offers.
        setKeep(
          (kept) =>
            new Set(
              plan.files
                .filter((file) => file.source === "conflict" && kept.has(file.path))
                .map((file) => file.path),
            ),
        );
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        if (error instanceof CustomBenchmarkRequestError && error.status === 409 && error.code === "fork_up_to_date") {
          setState({ kind: "current" });
          return;
        }
        setState({
          kind: "failed",
          message: error instanceof Error ? error.message : "Could not load the update",
        });
      });
    return () => controller.abort();
  }, [taskId, reads]);

  // Declared before the focus effect, so it records the opener, not the dialog.
  useRestoreFocus();
  useEffect(() => {
    dialogRef.current?.focus();
  }, []);

  const apply = useMutation({
    /** Saves the update from the previewed origin version with the conflicts kept at the click,
     * passed in because useMutation applies each render's options only after it commits. */
    mutationFn: ({ plan, kept }: { plan: ForkUpdatePlan; kept: string[] }) =>
      updateFork(taskId, plan.toVersion, kept),
    /** Refreshes what a save refreshes, then shows a catch-up here or opens the new version. */
    onSuccess: (updated, { plan }) => {
      // Refresh what a saved version refreshes, since this version is now superseded.
      refreshAfterUpdate(queryClient, identity.userId, [taskId]);
      if (!mounted.current) return;
      // The fork already held every change, so the server kept this version current.
      if (updated.id === taskId) setFollowed(plan.toVersion);
      else if (onSaved) onSaved();
      else {
        // The task page may keep this button mounted across the push, so close first.
        onClose();
        router.push(taskPageHref(updated.id));
      }
    },
    onError: () => {
      // A refusal may mean the origin or the fork moved on, so reread the update and
      // every chip a save rereads; the error stays shown with the new plan.
      void queryClient.invalidateQueries({
        queryKey: queryKeys.previewWorkspace(taskId, identity.userId),
      });
      void queryClient.invalidateQueries({ queryKey: ["tasks", identity.userId] });
      void queryClient.invalidateQueries({ queryKey: ["custom-benchmarks", identity.userId] });
      if (mounted.current) setReads((count) => count + 1);
    },
  });

  const plan = state.kind === "ready" ? state.plan : null;
  const keepsEdits =
    plan?.files.some((file) => file.source === "fork" || keep.has(file.path)) ?? false;

  return (
    <Overlay
      label="Update fork"
      dialogRef={dialogRef}
      onClose={() => {
        if (!apply.isPending) onClose();
      }}
    >
      <div className="mb-3 flex items-center gap-3">
        <h2 className="text-[15px] font-semibold">
          {plan ? `Update from origin v${plan.fromVersion} to v${plan.toVersion}` : "Update fork"}
        </h2>
        <div className="flex-1" />
        <Button disabled={apply.isPending} onClick={onClose}>Close</Button>
      </div>

      {state.kind === "loading" ? (
        <p className="font-mono text-[11.5px] text-faint">loading the update…</p>
      ) : null}
      {state.kind === "current" ? (
        <p role="status" className="font-mono text-[11.5px] text-ok">
          This fork is up to date. There’s nothing to update.
        </p>
      ) : null}
      {state.kind === "failed" ? (
        <p role="alert" className="font-mono text-[11.5px] text-err">
          {state.message}
        </p>
      ) : null}
      {/* Outside the plan, so a refusal stays shown when the reread plan fails to load. */}
      {apply.error ? (
        <p role="alert" className="mb-3 font-mono text-[11.5px] text-err">
          Update failed: {apply.error.message}
        </p>
      ) : null}
      {followed !== null ? (
        <p role="status" className="font-mono text-[11.5px] text-ok">
          This version now follows origin v{followed} without a new version.
        </p>
      ) : null}
      {plan && followed === null ? (
        <div className="grid gap-3">
          <ul className="grid gap-1.5">
            {plan.files.map((file) => (
              <li key={file.path} className="flex flex-wrap items-center gap-2 text-[12.5px]">
                <span className="font-mono">{file.path}</span>
                <Chip tone={file.source === "conflict" ? "warn" : undefined}>
                  {SOURCE_LABEL[file.source]}
                </Chip>
                {file.source === "conflict" ? (
                  <label className="flex items-center gap-1.5">
                    <input
                      type="checkbox"
                      aria-label={`Keep my copy of ${file.path}`}
                      checked={keep.has(file.path)}
                      disabled={apply.isPending}
                      onChange={(event) => {
                        const next = new Set(keep);
                        if (event.target.checked) next.add(file.path);
                        else next.delete(file.path);
                        setKeep(next);
                      }}
                    />
                    Keep my copy
                  </label>
                ) : null}
              </li>
            ))}
          </ul>
          {keepsEdits ? (
            <p role="status" className="font-mono text-[11.5px] text-muted">
              Your edits make the new version a draft, as a private save is.
            </p>
          ) : null}
          <div>
            <Button
              variant="primary"
              disabled={apply.isPending}
              onClick={/** Save the plan and kept conflicts this render shows. */ () =>
                void apply.mutateAsync({ plan, kept: [...keep] }).catch(/** The dialog's alert shows the refusal. */ () => undefined)}
            >
              {apply.isPending ? "Updating…" : `Update to v${plan.toVersion}`}
            </Button>
          </div>
        </div>
      ) : null}
    </Overlay>
  );
}

// At 500 members, previews rendered 250,500 rows and used ~3 s CPU (2026-11-16).
// Display the shared 500-row page size; every member still previews and saves.
const UPDATE_PROGRESS_PAGE_SIZE = 500;

/** The message of a refused request. */
function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : "The request failed";
}

/** Reads a fresh complete list on open, with cancellable loading and explicit retry. */
export function UpdateAllLoader({ benchmarkId, onClose }: { benchmarkId: string; onClose: () => void }) {
  const dialogRef = useRef<HTMLElement>(null);
  const [attempt, setAttempt] = useState(0);
  const [state, setState] = useState<
    { kind: "loading" } | { kind: "failed"; message: string } | { kind: "ready"; forks: readonly BehindFork[] }
  >({ kind: "loading" });
  useRestoreFocus();
  useEffect(() => {
    dialogRef.current?.focus();
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    void fetchBehindForks(benchmarkId, controller.signal).then((forks) => {
      if (!controller.signal.aborted) setState({ kind: "ready", forks });
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setState({ kind: "failed", message: messageOf(error) });
    });
    return () => controller.abort();
  }, [attempt, benchmarkId]);

  /** Restarts a failed read while keeping keyboard focus inside the overlay. */
  function retry() {
    dialogRef.current?.focus();
    setState({ kind: "loading" });
    setAttempt((current) => current + 1);
  }

  if (state.kind === "ready") return <UpdateAllDialog forks={state.forks} onClose={onClose} />;
  return (
    <Overlay label="Update all to latest version" dialogRef={dialogRef} onClose={onClose}>
      <div className="mb-3 flex items-center gap-3">
        <h2 className="text-[15px] font-semibold">Update all to latest version</h2>
        <div className="flex-1" />
        <Button onClick={onClose}>Close</Button>
      </div>
      {state.kind === "loading" ? <p role="status" className="font-mono text-[11.5px] text-muted">Loading members…</p> : (
        <>
          <p role="alert" className="mb-3 font-mono text-[11.5px] text-err">{state.message}</p>
          <Button onClick={retry}>Retry</Button>
        </>
      )}
    </Overlay>
  );
}

/** Previews each behind member in turn, then on Update all saves each in turn with the
 *  origin's copy of every conflict; a refusal shows on its row and the rest go on. */
export function UpdateAllDialog({
  forks,
  onClose,
}: {
  forks: readonly BehindFork[];
  onClose: () => void;
}) {
  const { identity } = useIdentity();
  const queryClient = useQueryClient();
  const mounted = useMountedRef();
  const dialogRef = useRef<HTMLElement>(null);
  // The list as opened: the refresh at the end rereads the behind list, which must not
  // restart the previews.
  const [members] = useState(forks);
  const [progress] = useState(() => createForkUpdateProgress(members.length));
  const [page, setPage] = useState(0);
  const [phase, setPhase] = useState<"preview" | "saving" | "done">("preview");
  const start = page * UPDATE_PROGRESS_PAGE_SIZE;

  useEffect(() => {
    const controller = new AbortController();
    void (async () => {
      // One request at a time, each started by the previous answer: no timer or concurrency
      // setting (Code rules 10, 12).
      for (const fork of members) {
        try {
          const plan = await fetchForkUpdatePlan(fork.taskId, controller.signal);
          if (controller.signal.aborted) return;
          const conflicts = plan.files.filter((file) => file.source === "conflict");
          progress.mark(fork.taskId, {
            kind: "ready",
            toVersion: plan.toVersion,
            conflicts: conflicts.map((file) => file.path),
          });
        } catch (error) {
          if (controller.signal.aborted) return;
          void queryClient.invalidateQueries({
            queryKey: queryKeys.previewWorkspace(fork.taskId, identity.userId),
          });
          progress.mark(fork.taskId, { kind: "refused", message: messageOf(error) });
        }
      }
    })();
    return () => controller.abort();
  }, [identity.userId, members, progress, queryClient]);

  useRestoreFocus();
  useEffect(() => {
    dialogRef.current?.focus();
  }, []);

  /** Saves each ready member in turn; closing the dialog stops after the one in flight. */
  async function updateAll() {
    setPhase("saving");
    const tried: string[] = [];
    for (const fork of members) {
      const state = progress.get(fork.taskId).state;
      if (state.kind !== "ready") continue;
      const toVersion = state.toVersion;
      // Closing stops after the in-flight save; its result still refreshes, and reopening
      // lists the members still behind.
      if (!mounted.current) break;
      progress.mark(fork.taskId, { kind: "saving" });
      tried.push(fork.taskId);
      try {
        // Bulk updates use the origin's copy because they have no per-file choice; a moved
        // target is refused and shown on its row.
        const saved = await updateFork(fork.taskId, toVersion, []);
        progress.mark(
          fork.taskId,
          saved.id === fork.taskId
            ? { kind: "followed", version: toVersion }
            : { kind: "saved", version: saved.version, state: saved.state },
        );
      } catch (error) {
        progress.mark(fork.taskId, { kind: "failed", message: messageOf(error) });
      }
    }
    refreshAfterUpdate(queryClient, identity.userId, tried);
    if (mounted.current) setPhase("done");
  }

  return (
    <Overlay label="Update all to latest version" dialogRef={dialogRef} onClose={onClose}>
      <div className="mb-3 flex items-center gap-3">
        <h2 className="text-[15px] font-semibold">
          Update {members.length} {members.length === 1 ? "member" : "members"} to the latest version
        </h2>
        <div className="flex-1" />
        <Button onClick={onClose}>Close</Button>
      </div>
      <ul className="mb-3 grid max-h-[50vh] gap-1.5 overflow-y-auto">
        {members.slice(start, start + UPDATE_PROGRESS_PAGE_SIZE).map((fork) => (
          <MemberProgressRow key={fork.taskId} fork={fork} progress={progress} />
        ))}
      </ul>
      {members.length > UPDATE_PROGRESS_PAGE_SIZE ? (
        <div className="mb-3 flex items-center gap-2 font-mono text-[11px] text-muted">
          <span>{start + 1}–{Math.min(start + UPDATE_PROGRESS_PAGE_SIZE, members.length)} of {members.length}</span>
          <Button size="sm" disabled={page === 0} onClick={() => setPage(page - 1)}>Previous</Button>
          <Button size="sm" disabled={start + UPDATE_PROGRESS_PAGE_SIZE >= members.length} onClick={() => setPage(page + 1)}>Next</Button>
        </div>
      ) : null}
      <UpdateAllAction progress={progress} phase={phase} onUpdate={() => void updateAll()} />
    </Overlay>
  );
}

/** Subscribes one displayed member without revisiting the other rows. */
const MemberProgressRow = memo(function MemberProgressRow({ fork, progress }: {
  fork: BehindFork;
  progress: ForkUpdateProgress;
}) {
  /** Registers this displayed member's listener. */
  const subscribe = useCallback((listener: () => void) => progress.subscribe(fork.taskId, listener), [fork.taskId, progress]);
  /** Reads this member without rebuilding its snapshot. */
  const getSnapshot = useCallback(() => progress.get(fork.taskId), [fork.taskId, progress]);
  const snapshot = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  return (
    <li className="flex flex-wrap items-center gap-2 text-[12.5px]">
      <span className="font-mono">{fork.org}/{fork.name}</span>
      <span className="font-mono text-[11px] text-faint">
        v{fork.fromVersion} → v{snapshot.toVersion ?? fork.toVersion}
      </span>
      <MemberStatus state={snapshot.state} />
    </li>
  );
});

/** Updates only the action when preview eligibility changes. */
function UpdateAllAction({ progress, phase, onUpdate }: {
  progress: ForkUpdateProgress;
  phase: "preview" | "saving" | "done";
  onUpdate: () => void;
}) {
  const summary = useSyncExternalStore(progress.subscribeSummary, progress.getSummary, progress.getSummary);
  return (
    <Button variant="primary" disabled={phase !== "preview" || summary.checking !== 0 || summary.ready === 0} onClick={onUpdate}>
      {phase === "saving" ? "Updating…" : phase === "done" ? "Updated" : "Update all"}
    </Button>
  );
}

/** A member's row status: its conflicts once previewed, its refusal, or what its save did. */
function MemberStatus({ state }: { state: MemberState }) {
  switch (state.kind) {
    case "checking":
      return <span className="font-mono text-[11px] text-accent">checking…</span>;
    case "saving":
      return <span className="font-mono text-[11px] text-accent">updating…</span>;
    case "ready":
      return state.conflicts.length > 0 ? (
        <Chip tone="warn" title={`The origin's copy wins: ${state.conflicts.join(", ")}`}>
          {state.conflicts.length} {state.conflicts.length === 1 ? "file" : "files"} both changed
        </Chip>
      ) : null;
    case "saved":
      return (
        <Chip tone="ok">
          {state.state === "draft" ? `updated to v${state.version}, a draft` : `updated to v${state.version}`}
        </Chip>
      );
    case "followed":
      return <Chip tone="ok">{`follows v${state.version}, no new version`}</Chip>;
    case "refused":
    case "failed":
      return <span className="font-mono text-[11px] text-err">{state.message}</span>;
  }
}
