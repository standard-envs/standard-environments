"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { type FormEvent, useEffect, useRef, useState } from "react";

import { StateChip } from "@/components/state-chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import type { Identity } from "@/contracts";
import { createNewDraft, createOrResumeForkDraft } from "@/data/authoring-client";
import { useDraftList, useTaskList } from "@/data/hooks";
import { useIdentity } from "@/lib/identity";
import { formatRelative } from "@/lib/utils";
import type { ModuleCapabilities } from "@/modules/types";

export default function TasksPage() {
  const { identity, capabilities } = useIdentity();
  return (
    <IdentityTasksPage
      key={identity.userId}
      identity={identity}
      capabilities={capabilities}
    />
  );
}

function IdentityTasksPage({
  identity,
  capabilities,
}: {
  identity: Identity;
  capabilities: ModuleCapabilities;
}) {
  const router = useRouter();
  const [offset, setOffset] = useState(0);
  const [forkTaskId, setForkTaskId] = useState<string>();
  const [forkName, setForkName] = useState("");
  const [forkDraftId, setForkDraftId] = useState<string>();
  const [forkError, setForkError] = useState<string>();
  const [isForking, setIsForking] = useState(false);
  const forkController = useRef<AbortController | undefined>(undefined);
  /* My Tasks: the corpus lives under /benchmarks — this page is the caller's
     own authored work (their id, contributed provenance), drafts included. */
  const { data, error, isPending } = useTaskList(identity.userId, offset, 50, {
    contributorId: identity.userId,
    provenance: "contributed",
  });
  /* Drafts are private authoring state, never Task rows -- the task listing
     cannot surface them, so they arrive from their own endpoint. */
  const drafts = useDraftList(identity.userId);
  const forkTask = data?.items.find((task) => task.id === forkTaskId);
  const [isCreating, setIsCreating] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [createOrg, setCreateOrg] = useState(identity.userId);
  const [createName, setCreateName] = useState("");
  const [createError, setCreateError] = useState<string>();
  const createController = useRef<AbortController | undefined>(undefined);

  useEffect(() => () => forkController.current?.abort(), []);
  useEffect(() => () => createController.current?.abort(), []);

  async function submitCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (isCreating || !createName) return;
    const controller = new AbortController();
    createController.current?.abort();
    createController.current = controller;
    setIsCreating(true);
    setCreateError(undefined);
    try {
      const result = await createNewDraft(
        createOrg,
        createName,
        "",
        identity.userId,
        controller.signal,
      );
      if (controller.signal.aborted) return;
      router.push(`/tasks/drafts/${result.draftId}`);
    } catch (createRequestError) {
      setCreateError(
        createRequestError instanceof Error
          ? createRequestError.message
          : "Create request failed",
      );
    } finally {
      if (!controller.signal.aborted) setIsCreating(false);
    }
  }

  async function submitFork(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!forkTask || isForking) return;
    const requestIdentity = identity.userId;
    const controller = new AbortController();
    forkController.current?.abort();
    forkController.current = controller;
    setIsForking(true);
    setForkError(undefined);
    setForkDraftId(undefined);
    try {
      const result = await createOrResumeForkDraft(
        forkTask.id,
        forkName,
        requestIdentity,
        controller.signal,
      );
      if (controller.signal.aborted) return;
      setForkDraftId(result.draftId);
      router.push(`/tasks/drafts/${result.draftId}`);
    } catch (forkRequestError) {
      setForkError(
        forkRequestError instanceof Error
          ? forkRequestError.message
          : "Fork request failed",
      );
    } finally {
      if (!controller.signal.aborted) setIsForking(false);
    }
  }

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        eyebrow="authoring workspace"
        title="My tasks"
        description="Draft, validate, run, and publish environments from one focused workspace."
        actions={
          <>
            <span className="font-mono text-[11px] text-faint">
              {data ? `${data.total} tasks` : "—"}
            </span>
            {capabilities.canWrite ? (
              <button
                type="button"
                className="button-primary"
                onClick={() => {
                  setCreateOpen((open) => !open);
                  setCreateError(undefined);
                }}
              >
                <span aria-hidden="true">+</span> New task
              </button>
            ) : null}
          </>
        }
      />

      <div className="mx-auto max-w-[1440px] p-4 sm:p-5">

      {createOpen && capabilities.canWrite ? (
        <form
          className="surface-card mb-4 grid max-w-md gap-3 p-4"
          onSubmit={submitCreate}
        >
          <p className="font-mono text-[11px] text-muted">
            A new draft opens in the workbench; nothing is published until it
            passes the validity gate and you publish it.
          </p>
          <label className="grid gap-1 text-[11.5px]">
            <span className="section-label">org</span>
            <input
              className="input"
              value={createOrg}
              onChange={(event) => setCreateOrg(event.target.value)}
              required
            />
          </label>
          <label className="grid gap-1 text-[11.5px]">
            <span className="section-label">name</span>
            <input
              className="input"
              value={createName}
              onChange={(event) => setCreateName(event.target.value)}
              placeholder="my-first-task"
              required
            />
          </label>
          {createError ? (
            <p role="alert" className="font-mono text-[11.5px] text-danger">
              {createError}
            </p>
          ) : null}
          <div className="flex gap-2">
            <button type="submit" className="button-primary" disabled={isCreating}>
              {isCreating ? "Creating…" : "Create draft"}
            </button>
            <button
              type="button"
              className="button-secondary"
              onClick={() => setCreateOpen(false)}
            >
              Cancel
            </button>
          </div>
        </form>
      ) : null}

      {drafts.data && drafts.data.length > 0 ? (
        <section aria-label="Drafts" className="surface-card mb-4 overflow-hidden">
          <div className="flex items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
            <span className="section-label">Drafts</span>
            <span className="font-mono text-[10.5px] text-faint">
              {drafts.data.length}
            </span>
          </div>
          <ul className="grid gap-2 p-3 sm:grid-cols-2 lg:grid-cols-3">
            {drafts.data.map((draft) => (
              <li key={draft.draftId}>
                <Link
                  href={`/tasks/drafts/${draft.draftId}`}
                  className="block rounded-xl border border-border-soft bg-panel px-3 py-2.5 transition-all hover:-translate-y-px hover:border-accent/45 hover:bg-elev"
                >
                  <span className="font-mono text-[12px] text-faint">
                    {draft.org}/
                  </span>
                  <span className="font-mono text-[12.5px] font-medium">
                    {draft.name}
                  </span>
                  <span className="ml-2 font-mono text-[10.5px] text-faint">
                    {draft.state} · {formatRelative(draft.updatedAt)}
                  </span>
                </Link>
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {isPending ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>
      ) : error ? (
        <p role="alert" className="p-4 font-mono text-[11.5px] text-danger">
          {error.message}
        </p>
      ) : data?.items.length === 0 ? (
        <p className="surface-card p-5 font-mono text-[11.5px] text-faint">
          You haven&apos;t authored any tasks yet. Create one, or clone a task
          from a <Link href="/benchmarks" className="underline">benchmark</Link>.
        </p>
      ) : (
        <div className="surface-card overflow-hidden">
          <table className="w-full border-collapse text-[12.5px]">
            <thead>
              <tr className="border-b border-border-soft text-left">
                {[
                  "Task",
                  "Domain",
                  "Category",
                  "State",
                  "Criteria",
                  "Last score",
                  "Updated",
                  ...(capabilities.canWrite ? ["Author"] : []),
                ].map((h) => (
                  <th
                    key={h}
                    className="section-label px-3.5 py-2 font-semibold"
                  >
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {data?.items.map((task) => (
                <tr
                  key={task.id}
                  className="border-b border-border-soft hover:bg-elev"
                >
                  <td className="px-3.5 py-2.5">
                    <Link href={`/tasks/${task.id}`} className="block">
                      <span className="font-mono text-[12px] text-faint">
                        {task.org}/
                      </span>
                      <span className="font-mono text-[12.5px] font-medium">
                        {task.name}
                      </span>
                      <span className="ml-2 font-mono text-[10.5px] text-faint">
                        v{task.version}
                      </span>
                      <div className="mt-0.5 text-[12px] text-muted">
                        {task.title}
                      </div>
                    </Link>
                  </td>
                  <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
                    {task.domain ?? <span className="text-faint">—</span>}
                  </td>
                  <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
                    {task.category ?? <span className="text-faint">—</span>}
                  </td>
                  <td className="px-3.5 py-2.5">
                    <StateChip state={task.state} provenance={task.provenance} />
                  </td>
                  <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
                    {task.criteriaCount ?? <span className="text-faint">—</span>}
                  </td>
                  <td className="px-3.5 py-2.5 font-mono text-[11.5px]">
                    {task.lastScore === null ? (
                      <span className="text-faint">—</span>
                    ) : (
                      <span
                        className={task.lastScore >= 0.8 ? "text-ok" : "text-warn"}
                      >
                        {task.lastScore.toFixed(2)}
                      </span>
                    )}
                  </td>
                  <td className="px-3.5 py-2.5 font-mono text-[11px] text-faint">
                    {formatRelative(task.updatedAt)}
                  </td>
                  {capabilities.canWrite ? (
                    <td className="px-3.5 py-2.5">
                      {task.provenance === "benchmark_reference" ? (
                        // Author attribution is for user-authored or
                        // user-cloned work, same principle as the status
                        // chip. An imported benchmark task was never forked
                        // by anyone at this org — the "author" is the
                        // benchmark it was published from, named by the
                        // task's own `org` column (`GET /tasks` carries no
                        // dataset linkage per row, so this is the org tag
                        // the ingest actually gave the task -- it can differ
                        // from a publication's own `org`, e.g. gair's
                        // agencybench import tags its tasks `agencybench`).
                        <span className="font-mono text-[11.5px] text-muted">
                          {task.org}
                        </span>
                      ) : (
                        <button
                          type="button"
                          className="button-secondary"
                          aria-label={`Fork ${task.org}/${task.name}`}
                          onClick={() => {
                            setForkTaskId(task.id);
                            setForkName(`${task.name}-fork`);
                            setForkDraftId(undefined);
                            setForkError(undefined);
                          }}
                        >
                          Fork
                        </button>
                      )}
                    </td>
                  ) : null}
                </tr>
              ))}
            </tbody>
          </table>
          {data ? (
            <nav
              aria-label="Task pages"
              className="flex items-center justify-end gap-2 border-b border-border-soft px-3.5 py-2"
            >
              <button
                type="button"
                className="button-secondary"
                disabled={data.offset === 0}
                onClick={() => setOffset(Math.max(0, data.offset - data.limit))}
              >
                Previous page
              </button>
              <button
                type="button"
                className="button-secondary"
                disabled={data.offset + data.items.length >= data.total}
                onClick={() => setOffset(data.offset + data.limit)}
              >
                Next page
              </button>
            </nav>
          ) : null}
          {forkTask ? (
            <form
              className="m-3.5 grid max-w-md gap-2 rounded border border-border p-3"
              onSubmit={submitFork}
            >
              <p className="font-mono text-[11px] text-muted">
                Forking {forkTask.org}/{forkTask.name}
              </p>
              <label className="grid gap-1 font-mono text-[11px] text-faint">
                Fork name
                <input
                  className="rounded border border-border bg-elev px-2 py-1.5 text-foreground"
                  value={forkName}
                  minLength={1}
                  maxLength={128}
                  required
                  onChange={(event) => setForkName(event.target.value)}
                />
              </label>
              <button
                type="submit"
                className="button-primary justify-self-start"
                disabled={isForking}
              >
                {isForking ? "Creating fork…" : "Create fork"}
              </button>
              {forkDraftId ? (
                <p className="font-mono text-[11px] text-ok">
                  Draft created: <code>{forkDraftId}</code>
                </p>
              ) : null}
              {forkError ? (
                <p role="alert" className="font-mono text-[11px] text-danger">
                  {forkError}
                </p>
              ) : null}
            </form>
          ) : null}
        </div>
      )}

      {!capabilities.canWrite ? (
        <p className="px-3.5 py-3 font-mono text-[11px] text-faint">
          Read-only identity — authoring is disabled.
        </p>
      ) : null}
      </div>
    </div>
  );
}
