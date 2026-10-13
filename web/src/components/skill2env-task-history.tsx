"use client";

import { TERMINAL_JOB_STATUSES } from "@/lib/job-status";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useLayoutEffect, useRef, useState } from "react";

import { queryKeys } from "@/data/hooks";
import type { PlatformJob } from "@/data/client";
import { Skill2EnvTaskActions } from "./skill2env-task-actions";
import {
  deleteOwnerRuns,
  fetchSkillGeneration,
  fetchSkillTaskHistory,
  previewOwnerRunDeletion,
  revalidateSkillTask,
  type SkillGeneration,
} from "@/data/skill2env-client";

/** Shows immutable Skill2Env history and explicitly previews selected owner-run deletion. */
export function Skill2EnvTaskHistory(props: {
  taskId: string;
  userId: string;
  onRunsDeleted?: (jobIds: string[]) => void;
}) {
  return (
    <TaskHistoryScope key={JSON.stringify([props.taskId, props.userId])} {...props} />
  );
}

/** Retains controls and pending action results only within one task and owner. */
function TaskHistoryScope({
  taskId,
  userId,
  onRunsDeleted,
}: {
  taskId: string;
  userId: string;
  onRunsDeleted?: (jobIds: string[]) => void;
}) {
  const client = useQueryClient();
  const mounted = useRef(true);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const history = useQuery({
    queryKey: queryKeys.skill2envHistory(userId, taskId),
    queryFn: ({ signal }) => fetchSkillTaskHistory(taskId, signal),
    retry: false,
    refetchInterval: (query) =>
      query.state.status !== "error" &&
      query.state.data?.runs.some((run) => !TERMINAL_JOB_STATUSES.has(run.status))
        ? 1000
        : false,
  });
  const [selected, setSelected] = useState<string[]>([]);
  const [expanded, setExpanded] = useState(false);
  const [preview, setPreview] = useState<Awaited<
    ReturnType<typeof previewOwnerRunDeletion>
  > | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [validationContext, setValidation] = useState<{
    taskId: string;
    userId: string;
    generation: SkillGeneration;
  } | null>(null);
  const validation = validationContext?.taskId === taskId &&
    validationContext.userId === userId ? validationContext.generation : null;
  const validationQuery = useQuery({
    queryKey: ["skill2env", "generation", userId, validation?.generation_id],
    queryFn: ({ signal }) =>
      fetchSkillGeneration(validation!.generation_id, signal),
    enabled: !!validation?.generation_id,
    initialData: validation ?? undefined,
    retry: false,
    refetchInterval: (query) =>
      query.state.status === "error" ||
      TERMINAL_JOB_STATUSES.has(query.state.data?.status ?? "")
        ? false
        : 1000,
  });
  const validationId = validationQuery.data?.generation_id;
  const validationStatus = validationQuery.data?.status;
  useEffect(() => {
    if (validationId && TERMINAL_JOB_STATUSES.has(validationStatus ?? "")) {
      void client.invalidateQueries({
        queryKey: queryKeys.skill2envHistory(userId, taskId),
      });
    }
  }, [client, taskId, userId, validationId, validationStatus]);

  /** Performs a reviewed owner action and refreshes history without rewriting past run results. */
  async function act(kind: "preview" | "delete" | "validate") {
    if (busy) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      if (kind === "preview") {
        const result = await previewOwnerRunDeletion(selected);
        if (!mounted.current) return;
        setPreview(result);
        setExpanded(true);
      } else if (kind === "delete") {
        if (Date.parse(preview!.expires_at) <= Date.now())
          throw new Error(
            "The deletion preview expired. Keep runs, then preview your selection again.",
          );
        const result = await deleteOwnerRuns(preview!.preview_token);
        const deletedJobs = new Set(result.deleted_job_ids);
        const deletedTrials = new Set<string>();
        for (const [key, job] of client.getQueriesData<PlatformJob>({
          queryKey: ["job"],
        })) {
          if (key[2] === userId && job && deletedJobs.has(job.id)) {
            for (const trial of [...job.trialIds, ...job.liveTrialIds]) {
              deletedTrials.add(trial);
            }
          }
        }
        for (const [key, state] of client.getQueriesData<{
          active?: PlatformJob;
          latestSeen?: PlatformJob;
          trackedJobId?: string;
        }>({ queryKey: ["active-run"] })) {
          if (key[2] !== userId || !state) continue;
          for (const job of [state.active, state.latestSeen]) {
            if (job && deletedJobs.has(job.id)) {
              for (const trial of [...job.trialIds, ...job.liveTrialIds]) {
                deletedTrials.add(trial);
              }
            }
          }
          if (
            deletedJobs.has(state.trackedJobId ?? "") ||
            (state.active && deletedJobs.has(state.active.id))
          ) {
            client.removeQueries({ queryKey: key, exact: true });
          }
        }
        if (mounted.current && deletedJobs.size)
          onRunsDeleted?.(result.deleted_job_ids);
        /** Match only the selected owner's deleted job and retained-trial cache entries. */
        const removedQuery = ({ queryKey: key }: { queryKey: readonly unknown[] }) =>
          (key[0] === "job" && key[2] === userId &&
            deletedJobs.has(String(key[1]))) ||
          (key[0] === "job-logs" && key[1] === userId &&
            deletedJobs.has(String(key[2]))) ||
          (key[0] === "trial" && deletedTrials.has(String(key[1])) &&
            (key[2] === userId || key.at(-1) === userId));
        await client.cancelQueries({ predicate: removedQuery });
        client.removeQueries({ predicate: removedQuery });
        if (mounted.current) {
          setNotice(
            `Deleted ${result.deleted_job_ids.length} selected runs.${result.failed_job_ids.length ? ` ${result.failed_job_ids.length} could not be deleted.` : ""}`,
          );
          setPreview(null);
          setSelected(result.failed_job_ids);
        }
        await client.invalidateQueries({
          queryKey: queryKeys.previewWorkspace(taskId, userId),
        });
        await client.invalidateQueries({
          queryKey: queryKeys.taskRuns(taskId, userId),
        });
        await client.invalidateQueries({
          queryKey: queryKeys.activeRun(taskId, userId),
        });
        await client.invalidateQueries({
          queryKey: [...queryKeys.trials(taskId), userId],
        });
        await client.invalidateQueries({
          queryKey: queryKeys.skill2envSharingTrials(userId, taskId),
        });
        if (mounted.current) await history.refetch();
        else await client.invalidateQueries({
          queryKey: queryKeys.skill2envHistory(userId, taskId),
        });
      } else {
        const generation = await revalidateSkillTask(taskId);
        if (!mounted.current) return;
        setValidation({ taskId, userId, generation });
        setExpanded(true);
        setNotice(
          "Validation queued for this task version.",
        );
        await client.invalidateQueries({
          queryKey: ["skill2env", "generations", userId],
        });
      }
    } catch (failure) {
      if (mounted.current)
        setError(failure instanceof Error ? failure.message : "Request failed.");
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  if (history.isPending) return (
    <p role="status" className="m-3 text-[12px]">Loading Skill2Env history…</p>
  );
  if (history.isError) return (
    <div role="alert" className="m-3 text-[12px] text-danger">
      Could not load Skill2Env history.{" "}
      <button className="underline" onClick={() => void history.refetch()}>
        Retry history
      </button>
    </div>
  );
  if (history.data === null) return null;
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
        {validationQuery.data ? (
          <div className="grid gap-1">
            <p role="status" aria-label="Validation progress">
              Validation {validationQuery.data.status}
              {validationQuery.data.stage ? ` · ${validationQuery.data.stage}` : ""}
            </p>
            {validationQuery.data.error ? (
              <p role="alert" className="text-danger">{validationQuery.data.error}</p>
            ) : null}
            <ul>
              {validationQuery.data.candidates.map((candidate) => (
                <li key={candidate.variant}>
                  {candidate.task_name} · {candidate.status}
                  {candidate.reason ? ` · ${candidate.reason}` : ""}
                </li>
              ))}
            </ul>
          </div>
        ) : null}
        {validationQuery.isError ? (
          <p role="alert" className="text-danger">
            Could not read validation progress.{" "}
            <button className="underline" onClick={() => void validationQuery.refetch()}>
              Retry validation status
            </button>
          </p>
        ) : null}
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
          <p className="text-faint">Select up to 200 runs per deletion.</p>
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
                      disabled={
                        !TERMINAL_JOB_STATUSES.has(run.status) ||
                        (selected.length >= 200 && !selected.includes(run.job_id))
                      }
                      checked={selected.includes(run.job_id)}
                      onChange={(event) =>
                        setSelected(
                          event.target.checked
                            ? selected.length < 200
                              ? [...selected, run.job_id]
                              : selected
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
