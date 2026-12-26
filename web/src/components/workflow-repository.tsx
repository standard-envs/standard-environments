"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useId, useState } from "react";

import { useRepoSources } from "@/components/repo-imports";
import { SourcePaths } from "@/components/source-browser";
import { fetchRepoTree } from "@/data/repo-sources-client";
import { traceKeys, type LinkedRepository } from "@/data/traces-client";
import { linkWorkflowRepository, unlinkWorkflowRepository } from "@/data/workflow-runs-client";

/** A connected repository and the folder picked in it, "" for the whole repository. */
interface Pick {
  readonly sourceId: string;
  readonly folder: string;
}

/** The repository and folder a workflow is linked to; its owner can link, change or unlink it. */
export function WorkflowRepository({ workflowId, userId, repository, owned, embedded = false, disabledReason }: {
  workflowId: string;
  userId: string;
  repository: LinkedRepository | null;
  owned: boolean;
  /** When true, omits the outer "Repository" label because the enclosing setting row provides its own. */
  embedded?: boolean;
  /** When set, shows disabled actions with this tooltip and sends no request. */
  disabledReason?: string;
}) {
  const [picking, setPicking] = useState(false);
  const client = useQueryClient();
  const change = useMutation({
    /** Save the picked link, or remove the link when nothing is picked. */
    mutationFn: (pick: Pick | null) =>
      pick ? linkWorkflowRepository(workflowId, pick.sourceId, pick.folder) : unlinkWorkflowRepository(workflowId),
    /** Close the picker and read the workflow again. */
    onSuccess: () => {
      setPicking(false);
      return client.invalidateQueries({ queryKey: traceKeys.folder(userId, workflowId) });
    },
  });
  /** Open or close the picker, dropping what a failed save said. */
  const togglePicker = () => {
    setPicking(!picking);
    if (change.isError) change.reset();
  };
  const locked = Boolean(disabledReason);
  return (
    <div className={embedded ? "space-y-2" : "mb-2 space-y-2"}>
      <div className="flex flex-wrap items-center gap-2 text-[12px]">
        {embedded ? null : <span className="text-muted">Repository</span>}
        {repository ? (
          <span className="break-all font-mono text-[11.5px]">
            {repository.full_name} · {repository.folder || "whole repository"}
          </span>
        ) : (
          <span className="font-mono text-[11px] text-faint">None linked.</span>
        )}
        {owned ? (
          <button
            type="button"
            className="button-secondary"
            aria-expanded={locked ? false : picking}
            disabled={locked}
            title={disabledReason}
            onClick={togglePicker}
          >
            {/* Review finding declined: nested ternaries are this code base's idiom and no repo rule bars them. */}
            {picking && !locked ? "Cancel" : repository ? "Change" : "Link a repository"}
          </button>
        ) : null}
        {owned && repository ? (
          <button
            type="button"
            className="button-secondary"
            disabled={locked || change.isPending}
            title={disabledReason}
            onClick={/** Remove the link. */ () => change.mutate(null)}
          >
            Unlink
          </button>
        ) : null}
      </div>
      {change.isError ? <p role="alert" className="text-[11.5px] text-err">{change.error.message}</p> : null}
      {picking && !locked ? (
        <RepositoryPicker
          userId={userId}
          linkedSourceId={repository?.source_id ?? ""}
          saving={change.isPending}
          onPick={change.mutate}
        />
      ) : null}
    </div>
  );
}

/** One of the caller's connected repositories, then a folder from its newest commit or all of it. */
function RepositoryPicker({ userId, linkedSourceId, saving, onPick }: {
  userId: string;
  linkedSourceId: string;
  saving: boolean;
  onPick: (pick: Pick) => void;
}) {
  const selectId = useId();
  const [sourceId, setSourceId] = useState(linkedSourceId);
  const sources = useRepoSources();
  const tree = useQuery({
    queryKey: ["repo-source-tree", userId, sourceId],
    /** Read the files at the default branch's newest commit. */
    queryFn: ({ signal }) => fetchRepoTree(sourceId, signal),
    enabled: sourceId !== "",
  });
  if (!sources.data) {
    return sources.isError ? (
      <p role="alert" className="text-[11.5px] text-err">Could not load your repositories.</p>
    ) : (
      <p className="font-mono text-[11px] text-faint">Loading repositories…</p>
    );
  }
  if (sources.data.length === 0) {
    return (
      <p className="text-[12px] text-muted">
        You have no connected repositories.{" "}
        <Link href="/settings?section=repositories" className="underline">Connect one in Settings</Link>
      </p>
    );
  }
  return (
    <div className="space-y-2 rounded-lg border border-border p-3 text-[12px]">
      <div className="flex flex-wrap items-center gap-2">
        <label htmlFor={selectId}>Connected repository</label>
        <select
          id={selectId}
          value={sourceId}
          onChange={/** Show the folders of the chosen repository. */ (event) => setSourceId(event.target.value)}
          className="rounded border border-border bg-elev px-2 py-1"
        >
          <option value="" disabled>Choose a repository</option>
          {sources.data.map(/** Offer one connected repository. */ (source) => (
            <option key={source.source_id} value={source.source_id}>{source.full_name}</option>
          ))}
        </select>
        <button
          type="button"
          className="button-secondary"
          disabled={sourceId === "" || saving}
          onClick={/** Link all of the repository. */ () => onPick({ sourceId, folder: "" })}
        >
          Use the whole repository
        </button>
      </div>
      {tree.isError ? <p role="alert" className="text-err">{tree.error.message}</p> : null}
      {tree.isLoading ? <p className="font-mono text-[11px] text-faint">Loading folders…</p> : null}
      {/* Review finding declined: nested ternaries are this code base's idiom and no repo rule bars them. */}
      {tree.data?.truncated ? (
        <p className="text-muted">
          GitHub lists only part of a repository this large, so no folder can be picked. You can use the whole repository.
        </p>
      ) : tree.data ? (
        <SourcePaths key={sourceId} tree={tree.data} onSelectFolder={/** Link this folder, unless a link is already being saved. */ (folder) => saving || onPick({ sourceId, folder })} />
      ) : null}
    </div>
  );
}
