"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { type FormEvent, useEffect, useRef, useState } from "react";

import { AnalyzeTasks } from "@/components/analyze-control";
import { CustomBenchmarkCards } from "@/components/custom-benchmark-cards";
import {
  CustomBenchmarkForm,
  EMPTY_BENCHMARK_FIELDS,
} from "@/components/custom-benchmark-form";
import { repoImportKeys, useRepoSources } from "@/components/repo-imports";
import { StateChip } from "@/components/state-chip";
import { Skill2EnvSection } from "@/components/skill2env-section";
import { WorkspaceHeader } from "@/components/workspace-header";
import type { Identity } from "@/contracts";
import { createNewDraft } from "@/data/authoring-client";
import {
  createCustomBenchmark,
  type CustomBenchmarkFields,
} from "@/data/custom-benchmarks-client";
import { customBenchmarkKeys, useCustomBenchmarks } from "@/data/custom-benchmarks-hooks";
import { useDraftList, useTaskList } from "@/data/hooks";
import { orgKeys, useOrgs } from "@/data/orgs-hooks";
import { linkRepoBenchmark, startRepoImport, type RepoImport } from "@/data/repo-sources-client";
import { useIdentity } from "@/lib/identity";
import { formatRelative } from "@/lib/utils";
import type { ModuleCapabilities } from "@/modules/types";

/** The forks beside the header's count, which covers only the caller's own tasks. */
function forkCount(total: number | undefined): string {
  return total ? ` · ${total} fork${total === 1 ? "" : "s"}` : "";
}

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

/** The caller's own tasks, drafts and forks, with the New task and custom benchmark
 *  forms; a benchmark made with a repository is linked to it and its import started. */
function IdentityTasksPage({
  identity,
  capabilities,
}: {
  identity: Identity;
  capabilities: ModuleCapabilities;
}) {
  const router = useRouter();
  const [offset, setOffset] = useState(0);
  const [forkOffset, setForkOffset] = useState(0);
  // Picked tasks by id with their names, kept across pages for the Analyze note.
  const [selected, setSelected] = useState<ReadonlyMap<string, string>>(new Map());
  /* My Tasks: the corpus lives under /benchmarks — this page is the caller's
     own authored work (their id, contributed provenance), drafts included. */
  const { data, error, isPending } = useTaskList(identity.userId, offset, 50, {
    contributorId: identity.userId,
    provenance: "contributed",
  });
  /* Drafts are private authoring state, never Task rows -- the task listing
     cannot surface them, so they arrive from their own endpoint. */
  const drafts = useDraftList(identity.userId);
  /* Forks keep their parent's benchmark provenance, so they list apart. */
  const forks = useTaskList(identity.userId, forkOffset, 50, {
    contributorId: identity.userId,
    provenance: "benchmark_reference",
    forked: true,
  });
  const [isCreating, setIsCreating] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [createOrg, setCreateOrg] = useState(identity.userId);
  const [createName, setCreateName] = useState("");
  const orgs = useOrgs(identity.userId);
  const [createError, setCreateError] = useState<string>();
  const createController = useRef<AbortController | undefined>(undefined);
  const benchmarkController = useRef<AbortController | undefined>(undefined);
  const queryClient = useQueryClient();
  const benchmarks = useCustomBenchmarks(identity.userId);
  const [benchmarkOpen, setBenchmarkOpen] = useState(false);
  const [benchmarkFields, setBenchmarkFields] =
    useState<CustomBenchmarkFields>(EMPTY_BENCHMARK_FIELDS);
  const [benchmarkBusy, setBenchmarkBusy] = useState(false);
  const [benchmarkError, setBenchmarkError] = useState<string>();
  // A repository fills the benchmark from its committed evals instead of forks.
  const [benchmarkRepo, setBenchmarkRepo] = useState("");
  const repoSources = useRepoSources(benchmarkOpen);
  // Set when the benchmark exists but its repository link or import did not start.
  const [createdId, setCreatedId] = useState<string>();
  // One create at a time: each navigates when it lands, so two would race.
  const creatingAny = isCreating || benchmarkBusy;

  /** Creates a custom benchmark and opens it; a refusal shows under the form. */
  async function submitBenchmark(fields: CustomBenchmarkFields) {
    if (creatingAny) return;
    const controller = new AbortController();
    benchmarkController.current?.abort();
    benchmarkController.current = controller;
    setBenchmarkBusy(true);
    setBenchmarkError(undefined);
    try {
      const created = await createCustomBenchmark(fields, controller.signal);
      void queryClient.invalidateQueries({ queryKey: customBenchmarkKeys.all(identity.userId) });
      if (benchmarkRepo) {
        let step = "could not link the repository";
        try {
          await linkRepoBenchmark(benchmarkRepo, created.benchmarkId);
          step = "its import did not start";
          const started = await startRepoImport(benchmarkRepo);
          // The benchmark page then sees it running and rereads its members on finish.
          queryClient.setQueryData(
            repoImportKeys.imports(identity.userId, benchmarkRepo),
            (earlier: RepoImport[] | undefined) => [started, ...(earlier ?? [])],
          );
        } catch (error) {
          // The benchmark exists: name it and which step failed, never re-create it.
          if (controller.signal.aborted) return;
          setCreatedId(created.benchmarkId);
          setBenchmarkError(
            `Created the benchmark, but ${step}: ${
              error instanceof Error ? error.message : "request failed"
            }`,
          );
          setBenchmarkBusy(false);
          return;
        } finally {
          void queryClient.invalidateQueries({
            queryKey: repoImportKeys.sources(identity.userId),
          });
        }
      }
      if (!controller.signal.aborted) router.push(`/benchmarks/custom/${created.benchmarkId}`);
    } catch (error) {
      if (controller.signal.aborted) return;
      setBenchmarkError(error instanceof Error ? error.message : "Create request failed");
      setBenchmarkBusy(false);
    }
  }

  // Leaving the page aborts a pending create, so neither one navigates the reader back.
  useEffect(
    () => () => {
      createController.current?.abort();
      benchmarkController.current?.abort();
    },
    [],
  );

  async function submitCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (creatingAny || !createName) return;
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
        controller.signal,
      );
      if (controller.signal.aborted) return;
      // A draft under an unused org claims it, so the org list is stale now.
      void queryClient.invalidateQueries({ queryKey: orgKeys.own(identity.userId) });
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

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        eyebrow="authoring workspace"
        title="My tasks"
        description="Draft, validate, run, and publish environments from one focused workspace."
        actions={
          <>
            <span className="font-mono text-[11px] text-faint">
              {data ? `${data.total} tasks${forkCount(forks.data?.total)}` : "—"}
            </span>
            {capabilities.canWrite ? (
              <button
                type="button"
                className="button-primary"
                disabled={creatingAny}
                onClick={() => {
                  setCreateOpen((open) => !open);
                  setCreateError(undefined);
                }}
              >
                <span aria-hidden="true">+</span> New task
              </button>
            ) : null}
            {capabilities.canWrite ? (
              <button
                type="button"
                className="button-secondary"
                disabled={creatingAny}
                onClick={() => {
                  setBenchmarkOpen((open) => !open);
                  // A closed form starts over, so an earlier benchmark or repository
                  // never carries into the next create.
                  setCreatedId(undefined);
                  setBenchmarkRepo("");
                  setBenchmarkError(undefined);
                }}
              >
                Create custom benchmark
              </button>
            ) : null}
          </>
        }
      />

      <div className="mx-auto max-w-[1440px] p-4 sm:p-5">

      <Skill2EnvSection userId={identity.userId} canWrite={capabilities.canWrite} />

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
              list="your-orgs"
              required
            />
            {/* Your orgs; an unused name becomes yours when the draft is created. */}
            <datalist id="your-orgs">
              {(orgs.data?.orgs ?? []).map((org) => (
                <option key={org.name} value={org.name}>{org.displayName ?? org.name}</option>
              ))}
            </datalist>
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
            <button type="submit" className="button-primary" disabled={creatingAny}>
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

      {benchmarkOpen && capabilities.canWrite ? (
        <section
          aria-label="New custom benchmark"
          className="surface-card mb-4 grid max-w-xl gap-3 p-4"
        >
          <p className="font-mono text-[11px] text-muted">
            A private benchmark you fill by forking tasks from any benchmark, or from a
            connected repository&apos;s committed evals.
          </p>
          <label className="grid gap-1 text-[11.5px]">
            <span className="section-label">repository</span>
            <select
              aria-label="Repository"
              className="input max-w-xs"
              value={benchmarkRepo}
              disabled={creatingAny}
              onChange={(event) => setBenchmarkRepo(event.target.value)}
            >
              <option value="">None: fill it by forking</option>
              {(repoSources.data ?? [])
                .filter((source) => source.benchmark_id === null)
                .map((source) => (
                  <option key={source.source_id} value={source.source_id}>
                    {source.full_name}
                  </option>
                ))}
            </select>
            {repoSources.error && !repoSources.data ? (
              <span role="alert" className="font-mono text-[10.5px] text-warn">
                Your repositories could not be read.{" "}
                <button
                  type="button"
                  className="underline"
                  onClick={() => void repoSources.refetch()}
                >
                  Retry
                </button>
              </span>
            ) : null}
            <span className="font-mono text-[10.5px] text-faint">
              Its evals are imported at the newest commit and kept current; connect
              repositories in Settings › Repositories.
            </span>
          </label>
          <CustomBenchmarkForm
            value={benchmarkFields}
            onChange={setBenchmarkFields}
            onSubmit={(fields) => void submitBenchmark(fields)}
            onCancel={() => {
              setBenchmarkOpen(false);
              setCreatedId(undefined);
              setBenchmarkRepo("");
            }}
            submitLabel={benchmarkBusy ? "Creating…" : "Create benchmark"}
            busy={creatingAny || createdId !== undefined}
            error={benchmarkError}
          />
          {createdId ? (
            <Link
              href={`/benchmarks/custom/${createdId}`}
              className="font-mono text-[11.5px] text-accent underline"
            >
              Open the benchmark
            </Link>
          ) : null}
        </section>
      ) : null}

      {benchmarks.isError ? (
        <p role="alert" className="mb-4 font-mono text-[11.5px] text-err">
          Could not load your benchmarks.{" "}
          <button type="button" className="underline" onClick={() => void benchmarks.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
      {benchmarks.data ? (
        <section aria-label="My benchmarks" className="surface-card mb-4 overflow-hidden">
          <div className="flex items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
            <span className="section-label">My benchmarks</span>
            <span className="font-mono text-[10.5px] text-faint">
              {benchmarks.data.length}
            </span>
          </div>
          {benchmarks.data.length > 0 ? (
            <CustomBenchmarkCards benchmarks={benchmarks.data} />
          ) : (
            <p className="px-4 py-3 font-mono text-[11px] text-faint">
              No custom benchmarks yet. Fork tasks from a{" "}
              <Link href="/benchmarks" className="underline">
                benchmark
              </Link>{" "}
              into a new one, or create one here.
            </p>
          )}
        </section>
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

      {forks.isError ? (
        <p role="alert" className="mb-4 font-mono text-[11.5px] text-err">
          Could not load your forks.{" "}
          <button type="button" className="underline" onClick={() => void forks.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
      {forks.data && forks.data.total > 0 ? (
        <section aria-label="Forks" className="surface-card mb-4 overflow-hidden">
          <div className="flex items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
            <span className="section-label">Forks</span>
            <span className="font-mono text-[10.5px] text-faint">
              {forks.data.total}
            </span>
          </div>
          <ul className="grid gap-2 p-3 sm:grid-cols-2 lg:grid-cols-3">
            {forks.data.items.map((task) => (
              <li key={task.id}>
                <Link
                  href={`/tasks/${task.id}`}
                  className="block rounded-xl border border-border-soft bg-panel px-3 py-2.5 transition-all hover:-translate-y-px hover:border-accent/45 hover:bg-elev"
                >
                  <span className="font-mono text-[12px] text-faint">{task.org}/</span>
                  <span className="font-mono text-[12.5px] font-medium">{task.name}</span>
                  <span className="ml-2 font-mono text-[10.5px] text-faint">
                    v{task.version} · {formatRelative(task.updatedAt)}
                  </span>
                  <div className="mt-0.5 truncate text-[12px] text-muted">{task.title}</div>
                </Link>
              </li>
            ))}
          </ul>
          {forks.data.total > forks.data.items.length ? (
            <nav
              aria-label="Fork pages"
              className="flex items-center justify-end gap-2 border-t border-border-soft px-3.5 py-2"
            >
              <button
                type="button"
                className="button-secondary"
                disabled={forks.data.offset === 0}
                onClick={() => setForkOffset(Math.max(0, forks.data.offset - forks.data.limit))}
              >
                Previous forks
              </button>
              <button
                type="button"
                className="button-secondary"
                disabled={forks.data.offset + forks.data.items.length >= forks.data.total}
                onClick={() => setForkOffset(forks.data.offset + forks.data.limit)}
              >
                Next forks
              </button>
            </nav>
          ) : null}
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
          You haven&apos;t authored any tasks yet. Create one, or fork a task
          from a <Link href="/benchmarks" className="underline">benchmark</Link>.
        </p>
      ) : (
        <div className="surface-card overflow-hidden">
          {selected.size > 0 ? (
            <div className="flex items-center gap-3 border-b border-border-soft bg-elev/65 px-3.5 py-2">
              <span className="font-mono text-[11px] text-muted">{selected.size} selected</span>
              <AnalyzeTasks tasks={[...selected].map(([id, label]) => ({ id, label }))} />
              <button type="button" className="font-mono text-[11px] text-faint underline" onClick={() => setSelected(new Map())}>
                Clear
              </button>
            </div>
          ) : null}
          <table className="w-full border-collapse text-[12.5px]">
            <thead>
              <tr className="border-b border-border-soft text-left">
                <th className="w-8 px-3.5 py-2">
                  <span className="sr-only">Select</span>
                </th>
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
                  <td className="px-3.5 py-2.5 align-top">
                    <input
                      type="checkbox"
                      aria-label={`Select ${task.org}/${task.name}`}
                      checked={selected.has(task.id)}
                      onChange={(event) => {
                        const next = new Map(selected);
                        if (event.target.checked) next.set(task.id, `${task.org}/${task.name}`);
                        else next.delete(task.id);
                        setSelected(next);
                      }}
                    />
                  </td>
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
                      <span className="font-mono text-[11.5px] text-muted">
                        {task.org}
                      </span>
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
