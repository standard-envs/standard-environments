"use client";

import { TERMINAL_JOB_STATUSES } from "@/lib/job-status";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";

import { queryKeys } from "@/data/hooks";
import { Skill2EnvTaskActions } from "./skill2env-task-actions";
import {
  deleteOwnerRuns,
  fetchSkillTaskHistory,
  previewOwnerRunDeletion,
  revalidateSkillTask,
} from "@/data/skill2env-client";



/** Shows immutable Skill2Env history and explicitly previews selected owner-run deletion. */
export function Skill2EnvTaskHistory({
  taskId,
  userId,
}: {
  taskId: string;
  userId: string;
}) {
  const client = useQueryClient();
  const history = useQuery({
    queryKey: ["skill2env", "history", userId, taskId],
    queryFn: ({ signal }) => fetchSkillTaskHistory(taskId, signal),
    retry: false,
  });
  const [selected, setSelected] = useState<string[]>([]);
  const [expanded, setExpanded] = useState(false);
  const [preview, setPreview] = useState<Awaited<
    ReturnType<typeof previewOwnerRunDeletion>
  > | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  /** Performs a reviewed owner action and refreshes history without rewriting past run results. */
  async function act(kind: "preview" | "delete" | "validate") {
    if (busy) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      if (kind === "preview") {
        setPreview(await previewOwnerRunDeletion(selected));
        setExpanded(true);
      } else if (kind === "delete") {
        if (Date.parse(preview!.expires_at) <= Date.now())
          throw new Error(
            "The deletion preview expired. Keep runs, then preview your selection again.",
          );
        const result = await deleteOwnerRuns(preview!.preview_token);
        setNotice(
          `Deleted ${result.deleted_job_ids.length} selected runs.${result.failed_job_ids.length ? ` ${result.failed_job_ids.length} could not be deleted.` : ""}`,
        );
        setPreview(null);
        setSelected(result.failed_job_ids);
        await client.invalidateQueries({
          queryKey: queryKeys.previewWorkspace(taskId, userId),
        });
        await client.invalidateQueries({
          queryKey: queryKeys.taskRuns(taskId, userId),
        });
        await history.refetch();
      } else {
        await revalidateSkillTask(taskId);
        setNotice(
          "Validation queued for this task version. Track progress in My Tasks → Skill2Env.",
        );
        await client.invalidateQueries({
          queryKey: ["skill2env", "generations", userId],
        });
      }
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Request failed.");
    } finally {
      setBusy(false);
    }
  }

  if (!history.data) return null;
  return (
    <details
      className="m-3 rounded-lg border border-border-soft text-[12px]"
      open={expanded}
      onToggle={(event) => setExpanded(event.currentTarget.open)}
    >
      <summary className="cursor-pointer px-3 py-2 font-medium">
        Skill2Env portfolio and run history
      </summary>
      <div className="grid gap-3 border-t border-border-soft p-3">
        <p className="text-faint">
          Based on{" "}
          <a
            href="https://github.com/NVlabs/Skill2Env"
            className="underline"
            target="_blank"
            rel="noreferrer"
          >
            Skill2Env by NVIDIA Research
          </a>
          . Editing keeps earlier runs and invalidates runtime validation for
          the new version.
        </p>
        <button
          type="button"
          className="button-secondary justify-self-start"
          disabled={busy}
          onClick={() => void act("validate")}
        >
          Revalidate this version
        </button>
        {history.data.versions.find((version) => version.task_id === taskId) ? (
          <Skill2EnvTaskActions
            taskId={taskId}
            digest={
              history.data.versions.find(
                (version) => version.task_id === taskId,
              )!.digest
            }
            name={`Version ${history.data.versions.find((version) => version.task_id === taskId)!.version}`}
            userId={userId}
            canWrite
          />
        ) : null}
        <ul className="grid gap-1">
          {history.data.versions.map((version) => (
            <li key={version.task_id}>
              <Link href={`/tasks/${version.task_id}`} className="underline">
                Version {version.version}
              </Link>{" "}
              ·{" "}
              {version.current
                ? "Current task version"
                : "Earlier task version"}
            </li>
          ))}
        </ul>
        <p className="text-faint">
          Earlier versions keep their recorded scores and artifacts.
          Current-version summaries exclude earlier runs.
        </p>
        <fieldset disabled={busy || !!preview} className="grid gap-2">
          <legend className="mb-2 font-medium">
            Select completed runs to delete
          </legend>
          {history.data.runs.length === 0 ? (
            <p className="text-faint">No runs yet.</p>
          ) : (
            <ul className="grid gap-2">
              {history.data.runs.map((run) => (
                <li key={run.job_id}>
                  <label className="flex items-start gap-2">
                    <input
                      type="checkbox"
                      className="mt-1"
                      disabled={!TERMINAL_JOB_STATUSES.has(run.status)}
                      checked={selected.includes(run.job_id)}
                      onChange={(event) =>
                        setSelected(
                          event.target.checked
                            ? [...selected, run.job_id]
                            : selected.filter((id) => id !== run.job_id),
                        )
                      }
                    />
                    <span>
                      <Link
                        href={`/tasks/${run.task_id}?job=${run.job_id}`}
                        className="underline"
                      >
                        {new Date(run.created_at).toLocaleString()}
                      </Link>{" "}
                      · {run.status}
                      {run.earlier_task_version
                        ? " · Earlier task version"
                        : ""}
                      {!TERMINAL_JOB_STATUSES.has(run.status)
                        ? " · Active runs cannot be deleted"
                        : ""}
                    </span>
                  </label>
                </li>
              ))}
            </ul>
          )}
        </fieldset>
        {preview ? (
          <div
            role="alertdialog"
            aria-label="Confirm selected run deletion"
            className="grid gap-2 rounded-lg border border-danger/40 p-3"
          >
            <p>
              Delete {preview.job_ids.length} selected runs and their results,
              traces, and artifacts? This cannot be undone. Task versions and
              other runs remain available.
            </p>
            <ul className="break-all font-mono text-[10px]">
              {preview.job_ids.map((id) => (
                <li key={id}>{id}</li>
              ))}
            </ul>
            <div className="flex gap-2">
              <button
                className="button-primary"
                disabled={busy || !preview.job_ids.length}
                onClick={() => void act("delete")}
              >
                Delete selected runs
              </button>
              <button
                className="button-secondary"
                disabled={busy}
                onClick={() => setPreview(null)}
              >
                Keep runs
              </button>
            </div>
          </div>
        ) : (
          <button
            className="button-secondary justify-self-start"
            disabled={busy || selected.length === 0}
            onClick={() => void act("preview")}
          >
            Preview selected run deletion
          </button>
        )}
        {notice ? (
          <p role="status" className="text-ok">
            {notice}
          </p>
        ) : null}
        {error ? (
          <p role="alert" className="text-danger">
            {error}
          </p>
        ) : null}
      </div>
    </details>
  );
}
