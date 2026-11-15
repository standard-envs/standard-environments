"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import type { ForkOrigin, ForkUpdatePlan, ForkUpdateSource } from "@/contracts";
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
      {/* On document.body: the task header's backdrop blur makes it the containing block
          of a fixed child, so the overlay would take the header's size and hide the dialog's rows. */}
      {open
        ? createPortal(<ForkUpdateDialog taskId={taskId} onClose={() => setOpen(false)} />, document.body)
        : null}
    </>
  );
}

type PlanState =
  | { readonly kind: "loading" }
  | { readonly kind: "failed"; readonly message: string }
  | { readonly kind: "ready"; readonly plan: ForkUpdatePlan };

/** Shows the files an update changes, lets the owner keep their copy of each conflict,
 *  and on Update opens the fork's new version. */
function ForkUpdateDialog({ taskId, onClose }: { taskId: string; onClose: () => void }) {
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
      void queryClient.invalidateQueries({
        queryKey: queryKeys.previewWorkspace(taskId, identity.userId),
      });
      void queryClient.invalidateQueries({ queryKey: ["tasks", identity.userId] });
      void queryClient.invalidateQueries({ queryKey: ["custom-benchmarks", identity.userId] });
      if (!mounted.current) return;
      // The task page may keep this button mounted across the push, so close first.
      onClose();
      router.push(taskPageHref(updated.id));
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
    <div
      role="dialog"
      aria-label="Update fork"
      aria-modal="true"
      className="fixed inset-0 z-50 grid place-items-center bg-black/60 p-6"
      onKeyDown={(event) => {
        trapTab(event, dialogRef.current);
        if (event.key === "Escape") {
          event.stopPropagation();
          if (!apply.isPending) onClose();
        }
      }}
    >
      <section
        ref={dialogRef}
        tabIndex={-1}
        className="max-h-[85vh] w-full max-w-xl overflow-auto border border-border bg-panel p-5 shadow-xl outline-none"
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
      </section>
    </div>
  );
}
