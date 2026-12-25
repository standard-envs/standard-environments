"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import { RowMenu } from "@/components/ui/row-menu";
import { useWorkflowDownload } from "@/components/workflow-download";
import {
  deleteTraceFolder,
  fetchTraceFolderShares,
  keepRefinementSessions,
  renameTraceFolder,
  shareTraceFolder,
  traceKeys,
  unshareTraceFolder,
  type TraceFolder,
} from "@/data/traces-client";
import { useIdentity } from "@/lib/identity";
import { trapTab, useRestoreFocus } from "@/lib/modal-focus";
import { SITE_NAME } from "@/lib/site";

/** Read an error's sentence, or use the fallback when it has none. */
function errorText(cause: unknown, fallback: string): string {
  return cause instanceof Error ? cause.message : fallback;
}

/** State and actions for deleting one owned workflow from its row. */
export interface WorkflowDeletion {
  readonly confirming: boolean;
  readonly deleting: boolean;
  readonly error: string | null;
  readonly ask: () => void;
  readonly keep: () => void;
  readonly confirm: () => Promise<void>;
}

/** Delete a workflow: *onDeleting* puts its panels elsewhere away as the delete starts, the row
 * goes at once on success, and a refusal restores it. */
export function useWorkflowDeletion(
  userId: string,
  folderId: string,
  onDeleting?: () => void,
): WorkflowDeletion {
  const queryClient = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  /** Run the delete; on success drop the row immediately and clear its cached reads. */
  async function confirm(): Promise<void> {
    if (deleting) return;
    setConfirming(false);
    setDeleting(true);
    setError(null);
    onDeleting?.();
    try {
      await deleteTraceFolder(folderId);
      queryClient.setQueryData<TraceFolder[]>(traceKeys.folders(userId), (rows) =>
        rows?.filter((row) => row.folder_id !== folderId),
      );
      queryClient.removeQueries({ queryKey: traceKeys.folder(userId, folderId) });
      queryClient.removeQueries({ queryKey: traceKeys.shares(userId, folderId) });
    } catch (cause) {
      setDeleting(false);
      setError(errorText(cause, "Could not delete workflow."));
    }
  }

  /** Open the delete confirmation. */
  function ask() {
    setError(null);
    setConfirming(true);
  }

  /** Close the confirmation without deleting. */
  function keep() {
    setError(null);
    setConfirming(false);
  }

  return { confirming, deleting, error, ask, keep, confirm };
}

/** Inline form that renames one workflow, updates its cached list row and re-reads what its own page shows. */
function WorkflowRenameForm({
  folder,
  userId,
  onRenamed,
  onClose,
}: {
  readonly folder: TraceFolder;
  readonly userId: string;
  readonly onRenamed?: (workflow: TraceFolder) => void;
  readonly onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const inputId = useId();
  const [name, setName] = useState(folder.name);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  /** Validate and save the trimmed name, then close the form. */
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = name.trim();
    if (!trimmed) {
      setError("Enter a workflow name.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const updated = await renameTraceFolder(folder.folder_id, trimmed);
      queryClient.setQueryData<TraceFolder[]>(traceKeys.folders(userId), (rows) =>
        rows?.map((row) => (row.folder_id === folder.folder_id ? updated : row)),
      );
      void queryClient.invalidateQueries({ queryKey: traceKeys.folder(userId, folder.folder_id) });
      onRenamed?.(updated);
      onClose();
    } catch (cause) {
      setError(errorText(cause, "Could not rename workflow."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form
      onSubmit={(event) => void submit(event)}
      className="flex w-full flex-wrap items-end gap-2 border-t border-border-soft pt-1.5 text-[12px]"
    >
      <label htmlFor={inputId} className="grid gap-1 font-mono text-[10.5px] text-faint">
        Workflow name
        <input
          id={inputId}
          type="text"
          className="input h-7 w-56 max-w-full"
          autoFocus
          disabled={busy}
          value={name}
          onChange={(event) => {
            setError(null);
            setName(event.target.value);
          }}
        />
      </label>
      <Button type="submit" size="sm" disabled={busy}>
        {busy ? "Saving…" : "Save"}
      </Button>
      <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={onClose}>
        Cancel
      </Button>
      {error ? (
        <p role="alert" className="w-full font-mono text-[11.5px] text-err">
          {error}
        </p>
      ) : null}
    </form>
  );
}

/** Modal dialog that lists a workflow's sharees and changes or removes them by email. */
export function WorkflowSharing({
  folder,
  userId,
  onClose,
}: {
  readonly folder: TraceFolder;
  readonly userId: string;
  readonly onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const titleId = useId();
  const key = traceKeys.shares(userId, folder.folder_id);
  const shares = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchTraceFolderShares(folder.folder_id, signal),
  });
  const [email, setEmail] = useState("");
  const dialog = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLInputElement>(null);
  useRestoreFocus();
  useEffect(() => {
    input.current?.focus();
  }, []);
  const change = useMutation({
    mutationFn: async (action: { email: string } | { userId: string }) => {
      if ("userId" in action) await unshareTraceFolder(folder.folder_id, action.userId);
      else await shareTraceFolder(folder.folder_id, action.email);
    },
    onSuccess: async (_data, action) => {
      if ("email" in action) setEmail("");
      await queryClient.invalidateQueries({ queryKey: key });
    },
  });

  /** Share by the trimmed exact email shown in the form. */
  function submit(event: FormEvent) {
    event.preventDefault();
    change.mutate({ email: email.trim() });
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      className="fixed inset-0 z-50 grid place-items-center bg-black/60 p-6"
      onKeyDown={(event) => {
        trapTab(event, dialog.current);
        if (event.key === "Escape") onClose();
      }}
    >
      <div ref={dialog} className="surface-card w-full max-w-lg space-y-4 p-5">
        <h2 id={titleId} className="text-base font-medium">Share workflow</h2>
        <p className="text-sm text-muted">
          Share {folder.name} and its runs with an existing {SITE_NAME} account. They can read its
          groups, lanes and runs, and its repository, settings and refinement results if it has
          them. They cannot change anything.
        </p>
        <form onSubmit={submit} className="flex flex-wrap items-end gap-2">
          <label className="grid grow gap-1 text-sm">
            Account email
            <input
              ref={input}
              className="input"
              type="email"
              required
              autoComplete="off"
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              disabled={change.isPending}
            />
          </label>
          <Button type="submit" disabled={change.isPending || shares.isLoading || !email.trim()}>
            Share
          </Button>
        </form>
        <p className="text-xs text-muted">The recipient must sign in once before you can share.</p>
        {shares.isLoading ? <p role="status">Loading access…</p> : null}
        {shares.data?.length === 0 ? (
          <p className="text-sm text-muted">Not shared with anyone.</p>
        ) : null}
        <ul className="divide-y divide-border">
          {shares.data?.map((person) => (
            <li key={person.user_id} className="flex flex-wrap items-center gap-2 py-2 text-sm">
              <span className="grow">
                <span>{person.display_name || person.email || "Unnamed account"}</span>
                {person.display_name && person.email ? (
                  <span className="block text-xs text-muted">{person.email}</span>
                ) : null}
              </span>
              <Button
                size="sm"
                variant="ghost"
                disabled={change.isPending}
                onClick={() => change.mutate({ userId: person.user_id })}
              >
                Remove
              </Button>
            </li>
          ))}
        </ul>
        {change.error || shares.error ? (
          <p role="alert" className="text-sm text-err">
            {(change.error ?? shares.error)?.message}
          </p>
        ) : null}
        {change.isSuccess ? <p role="status" className="text-sm text-ok">Access updated.</p> : null}
        <div className="flex justify-end">
          <Button variant="ghost" onClick={onClose}>
            Done
          </Button>
        </div>
      </div>
    </div>
  );
}

/** Owner actions and inline panels for one workflow row: rename, share, download and delete,
 * and for an admin whether it keeps the sessions of refinement jobs. */
export function WorkflowManage({
  folder,
  userId,
  deletion,
  onRenamed,
}: {
  readonly folder: TraceFolder;
  readonly userId: string;
  readonly deletion: WorkflowDeletion;
  readonly onRenamed?: (workflow: TraceFolder) => void;
}) {
  const [renaming, setRenaming] = useState(false);
  const [sharing, setSharing] = useState(false);
  const download = useWorkflowDownload(folder);
  const { identity } = useIdentity();
  const queryClient = useQueryClient();
  const keep = useMutation({
    mutationFn: () => keepRefinementSessions(folder.folder_id, !folder.keeps_refinement),
    onSuccess: (updated) => {
      queryClient.setQueryData<TraceFolder[]>(traceKeys.folders(userId), (rows) =>
        rows?.map((row) => (row.folder_id === folder.folder_id ? updated : row)),
      );
    },
  });
  if (folder.owner_id !== userId) return null;
  return (
    <>
      <span className="inline-flex items-center">
        <RowMenu
          label={`Actions for ${folder.name}`}
          disabled={deletion.deleting}
          items={[
            {
              label: "Rename…",
              onSelect: () => {
                setSharing(false);
                setRenaming(true);
              },
            },
            {
              label: "Share…",
              onSelect: () => {
                setRenaming(false);
                setSharing(true);
              },
            },
            { label: "Download", disabled: download.running, onSelect: () => void download.start() },
            ...(identity.role === "admin"
              ? [{
                  label: folder.keeps_refinement ? "Stop keeping refinement sessions" : "Keep refinement sessions here",
                  disabled: keep.isPending,
                  onSelect: () => keep.mutate(),
                }]
              : []),
            { label: "Delete…", tone: "danger", onSelect: deletion.ask },
          ]}
        />
      </span>
      {deletion.deleting ? (
        <p role="status" className="w-full font-mono text-[11px] text-muted">
          Deleting…
        </p>
      ) : (
        <>
          {download.running ? (
            <p role="status" className="w-full font-mono text-[11px] text-muted">
              Downloading…
            </p>
          ) : null}
          {download.error ? (
            <p role="alert" className="w-full font-mono text-[11.5px] text-err">
              {download.error}
            </p>
          ) : null}
          {keep.error ? (
            <p role="alert" className="w-full font-mono text-[11.5px] text-err">
              {errorText(keep.error, "Could not change what this workflow keeps.")}
            </p>
          ) : null}
          {deletion.error ? (
            <p role="alert" className="w-full font-mono text-[11.5px] text-err">
              {deletion.error}
            </p>
          ) : null}
          {deletion.confirming ? (
            <div className="flex w-full flex-wrap items-center gap-2 border-t border-border-soft pt-1.5">
              <span className="font-mono text-[11px] text-muted">
                {`Delete "${folder.name}"? It leaves the list now for you and everyone you shared it with. Its runs and saved traces are deleted 30 days later. Stored files of uploaded traces are removed later by cleanup. Its keys stop working at once.`}
              </span>
              <Button size="sm" variant="danger" onClick={() => void deletion.confirm()}>
                Delete
              </Button>
              <Button size="sm" variant="ghost" autoFocus onClick={deletion.keep}>
                Keep
              </Button>
            </div>
          ) : null}
          {renaming ? (
            <WorkflowRenameForm
              folder={folder}
              userId={userId}
              onRenamed={onRenamed}
              onClose={() => setRenaming(false)}
            />
          ) : null}
          {sharing ? (
            <WorkflowSharing folder={folder} userId={userId} onClose={() => setSharing(false)} />
          ) : null}
        </>
      )}
    </>
  );
}
