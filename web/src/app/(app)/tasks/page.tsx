"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { type FormEvent, useEffect, useRef, useState } from "react";

import { StateChip } from "@/components/state-chip";
import type { Identity } from "@/contracts";
import { createOrResumeForkDraft } from "@/data/authoring-client";
import { useTaskList } from "@/data/hooks";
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
  const { data, error, isPending } = useTaskList(identity.userId, offset, 50);
  const forkTask = data?.items.find((task) => task.id === forkTaskId);

  useEffect(() => () => forkController.current?.abort(), []);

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
      <header className="flex h-[37px] items-center gap-3 border-b border-border bg-panel px-3.5">
        <span className="section-label">Tasks</span>
        <div className="flex-1" />
        <span className="font-mono text-[11px] text-faint">
          {data ? `${data.total} bundles` : "—"}
        </span>
      </header>

      {isPending ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>
      ) : error ? (
        <p role="alert" className="p-4 font-mono text-[11.5px] text-danger">
          {error.message}
        </p>
      ) : data?.items.length === 0 ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">
          No visible tasks.
        </p>
      ) : (
        <>
          <table className="w-full border-collapse text-[12.5px]">
            <thead>
              <tr className="border-b border-border-soft text-left">
                {[
                  "Task",
                  "Domain",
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
                    {task.domain}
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
        </>
      )}

      {!capabilities.canWrite ? (
        <p className="px-3.5 py-3 font-mono text-[11px] text-faint">
          Read-only identity — authoring is disabled.
        </p>
      ) : null}
    </div>
  );
}
