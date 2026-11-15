"use client";

import { type QueryClient, useMutation, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { type ReactNode, type RefObject, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import type { BehindFork, ForkOrigin, ForkUpdatePlan, ForkUpdateSource, TaskState } from "@/contracts";
import { fetchForkUpdatePlan, updateFork } from "@/data/custom-benchmarks-client";
import { queryKeys } from "@/data/hooks";
import { useIdentity } from "@/lib/identity";
import { trapTab, useRestoreFocus } from "@/lib/modal-focus";
import { taskPageHref } from "@/lib/task-links";
import { useMountedRef } from "@/lib/use-mounted";

const SOURCE_LABEL: Record<ForkUpdateSource, string> = {
  origin: "origin's change",
  fork: "your edit, kept",
  conflict: "both changed",
};

/** "Update to vM" beside the behind-origin chip, for the owner of a fork the server
 *  says may update; nothing otherwise. */
export function ForkUpdateButton({
  taskId,
  origin,
}: {
  taskId: string;
  origin: ForkOrigin | null | undefined;
}) {
  const { capabilities } = useIdentity();
  const [open, setOpen] = useState(false);
  const latest = origin?.canUpdate ? origin.latestVersion : null;
  // An open dialog outlives a reread that turns the update off, so a refusal's reason shows.
  if (latest === null && !open) return null;
  return (
    <>
      {latest !== null ? (
        <Button
          size="sm"
          disabled={!capabilities.canWrite}
          title={capabilities.canWrite ? `Bring origin v${latest}'s changes into this fork` : "Read-only identity"}
          onClick={() => setOpen(true)}
        >
          Update to v{latest}
        </Button>
      ) : null}
      {open ? <ForkUpdateDialog taskId={taskId} onClose={() => setOpen(false)} /> : null}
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
    /** Saves the update from the previewed origin version with the kept conflicts. */
    mutationFn: (plan: ForkUpdatePlan) => updateFork(taskId, plan.toVersion, [...keep]),
    onSuccess: (updated) => {
      // Refresh what a saved version refreshes, since this version is now superseded.
      refreshAfterUpdate(queryClient, identity.userId, [taskId]);
      if (!mounted.current) return;
      if (onSaved) onSaved();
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
      {plan ? (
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
              onClick={() => void apply.mutateAsync(plan).catch(() => undefined)}
            >
              {apply.isPending ? "Updating…" : `Update to v${plan.toVersion}`}
            </Button>
          </div>
        </div>
      ) : null}
    </Overlay>
  );
}

/** One behind member's progress through Update all. */
type MemberState =
  | { readonly kind: "checking" }
  | { readonly kind: "ready"; readonly toVersion: number; readonly conflicts: readonly string[] }
  | { readonly kind: "refused"; readonly message: string }
  | { readonly kind: "saving" }
  | { readonly kind: "saved"; readonly version: number; readonly state: TaskState }
  | { readonly kind: "failed"; readonly message: string };

/** The message of a refused request. */
function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : "The request failed";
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
  const [states, setStates] = useState<ReadonlyMap<string, MemberState>>(new Map());
  // The origin version each preview found, which the row shows once the origin moved on.
  const [targets, setTargets] = useState<ReadonlyMap<string, number>>(new Map());
  const [phase, setPhase] = useState<"preview" | "saving" | "done">("preview");
  /** Records one member's new state. */
  const mark = (taskId: string, state: MemberState) =>
    setStates((current) => new Map(current).set(taskId, state));

  useEffect(() => {
    const controller = new AbortController();
    void (async () => {
      // One request at a time, each started by the previous answer: no timer or concurrency
      // setting (Code rules 10, 12).
      for (const fork of members) {
        try {
          const plan = await fetchForkUpdatePlan(fork.taskId, controller.signal);
          if (controller.signal.aborted) return;
          setTargets((current) => new Map(current).set(fork.taskId, plan.toVersion));
          const conflicts = plan.files.filter((file) => file.source === "conflict");
          mark(fork.taskId, {
            kind: "ready",
            toVersion: plan.toVersion,
            conflicts: conflicts.map((file) => file.path),
          });
        } catch (error) {
          if (controller.signal.aborted) return;
          void queryClient.invalidateQueries({
            queryKey: queryKeys.previewWorkspace(fork.taskId, identity.userId),
          });
          mark(fork.taskId, { kind: "refused", message: messageOf(error) });
        }
      }
    })();
    return () => controller.abort();
  }, [identity.userId, members, queryClient]);

  useRestoreFocus();
  useEffect(() => {
    dialogRef.current?.focus();
  }, []);

  const ready = members.flatMap((fork) => {
    const state = states.get(fork.taskId);
    return state?.kind === "ready" ? [{ fork, toVersion: state.toVersion }] : [];
  });
  const previewed = members.every((fork) => (states.get(fork.taskId)?.kind ?? "checking") !== "checking");

  /** Saves each ready member in turn; closing the dialog stops after the one in flight. */
  async function updateAll() {
    setPhase("saving");
    const tried: string[] = [];
    for (const { fork, toVersion } of ready) {
      // Closing stops after the in-flight save; its result still refreshes, and reopening
      // lists the members still behind.
      if (!mounted.current) break;
      mark(fork.taskId, { kind: "saving" });
      tried.push(fork.taskId);
      try {
        // Bulk updates use the origin's copy because they have no per-file choice; a moved
        // target is refused and shown on its row.
        const saved = await updateFork(fork.taskId, toVersion, []);
        mark(fork.taskId, { kind: "saved", version: saved.version, state: saved.state });
      } catch (error) {
        mark(fork.taskId, { kind: "failed", message: messageOf(error) });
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
      <ul className="mb-3 grid gap-1.5">
        {members.map((fork) => (
          <li key={fork.taskId} className="flex flex-wrap items-center gap-2 text-[12.5px]">
            <span className="font-mono">
              {fork.org}/{fork.name}
            </span>
            <span className="font-mono text-[11px] text-faint">
              v{fork.fromVersion} → v{targets.get(fork.taskId) ?? fork.toVersion}
            </span>
            <MemberStatus state={states.get(fork.taskId) ?? { kind: "checking" }} />
          </li>
        ))}
      </ul>
      <Button
        variant="primary"
        disabled={phase !== "preview" || !previewed || ready.length === 0}
        onClick={() => void updateAll()}
      >
        {phase === "saving" ? "Updating…" : phase === "done" ? "Updated" : "Update all"}
      </Button>
    </Overlay>
  );
}

/** A member's row status: its conflicts once previewed, its refusal, or its new version. */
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
    case "refused":
    case "failed":
      return <span className="font-mono text-[11px] text-err">{state.message}</span>;
  }
}
