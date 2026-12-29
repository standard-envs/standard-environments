"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { Fragment, type FormEvent, useEffect, useRef, useState } from "react";

import {
  EMPTY_BENCHMARK_FIELDS,
  CustomBenchmarkFieldsEditor,
  benchmarkFieldsReady,
} from "@/components/custom-benchmark-form";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { OrgSlot, rawTitle } from "@/components/task-label";
import { Button } from "@/components/ui/button";
import {
  ForkChunkError,
  forkInChunks,
  prefillTaxonomy,
  type CustomBenchmarkFields,
  type ForkProgress,
  type ForkTarget,
} from "@/data/custom-benchmarks-client";
import {
  customBenchmarkKeys,
  useCustomBenchmarks,
  useTaxonomyRegistry,
} from "@/data/custom-benchmarks-hooks";
import type { CorpusTask } from "@/data/dataset-client";
import type { PersonName } from "@/data/person-names-client";
import { usePersonNames } from "@/data/person-names-hooks";
import { trapTab, useRestoreFocus } from "@/lib/modal-focus";

export type ForkCandidate = Pick<
  CorpusTask,
  "id" | "org" | "name" | "title" | "primaryDomainKey" | "primaryCapabilityKey"
>;

type Choice = "none" | "existing" | "new";

type Status =
  | { readonly kind: "resolving" }
  | { readonly kind: "resolve-failed"; readonly message: string }
  | { readonly kind: "choosing" }
  | { readonly kind: "forking"; readonly progress: ForkProgress }
  | { readonly kind: "failed"; readonly error: ForkChunkError }
  | { readonly kind: "done"; readonly progress: ForkProgress };

/**
 * Forks the chosen tasks into private runnable copies, optionally into one of
 * the caller's benchmarks; `resolveTasks` lets a whole-benchmark pick page ids in.
 */
export function ForkDialog({
  devUserId,
  count,
  resolveTasks,
  onClose,
}: {
  devUserId: string;
  count: number;
  resolveTasks: (signal: AbortSignal) => Promise<readonly ForkCandidate[]>;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const benchmarks = useCustomBenchmarks(devUserId);
  const registry = useTaxonomyRegistry();
  const [status, setStatus] = useState<Status>({ kind: "resolving" });
  const [candidates, setCandidates] = useState<readonly ForkCandidate[]>([]);
  const [choice, setChoice] = useState<Choice>("none");
  const [benchmarkId, setBenchmarkId] = useState("");
  const [fields, setFields] = useState<CustomBenchmarkFields>(EMPTY_BENCHMARK_FIELDS);
  const [formError, setFormError] = useState<string>();
  const resolveRef = useRef(resolveTasks);
  const dialogRef = useRef<HTMLElement>(null);
  // Closing mid-fork aborts the request; forks that already landed show in Evaluations.
  // Each run makes its own, since StrictMode's mount, cleanup, mount aborts one made early.
  const forkController = useRef<AbortController | undefined>(undefined);
  useEffect(() => () => forkController.current?.abort(), []);

  useEffect(() => {
    let live = true;
    // Closing the dialog stops a whole-benchmark resolution mid-walk.
    const controller = new AbortController();
    resolveRef
      .current(controller.signal)
      .then((tasks) => {
        if (!live) return;
        setCandidates(tasks);
        setFields((current) => ({ ...current, ...prefillTaxonomy(tasks) }));
        setStatus({ kind: "choosing" });
      })
      .catch((error: unknown) => {
        if (live) {
          setStatus({
            kind: "resolve-failed",
            message: error instanceof Error ? error.message : "Could not load the tasks",
          });
        }
      });
    return () => {
      live = false;
      controller.abort();
    };
  }, []);

  // Declared before the focus effect, so it records the opener, not the dialog.
  useRestoreFocus();
  useEffect(() => {
    dialogRef.current?.focus();
  }, []);

  const total = candidates.length;
  // Resolution drops a task a publication holds twice, so the heading follows it.
  const shown = status.kind === "resolving" || status.kind === "resolve-failed" ? count : total;
  const liveBenchmarks =
    benchmarks.data?.filter((item) => item.archivedAt === null && item.visibility === "private") ?? [];
  const ready =
    status.kind === "choosing" &&
    total > 0 &&
    (choice === "none" ||
      // A refresh can remove a benchmark that was archived or published after selection.
      (choice === "existing" && liveBenchmarks.some((item) => item.benchmarkId === benchmarkId)) ||
      (choice === "new" && benchmarkFieldsReady(fields, registry.data)));

  /** The chosen destination: no benchmark, an existing one, or a new one. */
  function target(): ForkTarget {
    if (choice === "existing") return { kind: "existing", benchmarkId };
    if (choice === "new") return { kind: "new", fields };
    return { kind: "none" };
  }

  /** Forks the ids in chunks, resuming from `prior`, and refreshes benchmarks and tasks after. */
  async function run(ids: readonly string[], prior?: ForkProgress) {
    const controller = new AbortController();
    forkController.current = controller;
    setStatus({ kind: "forking", progress: prior ?? { forks: [], benchmark: null } });
    // Reviewed (2026-09-30): the caller cannot change mid-run in production; the
    // WorkOS session fixes it, and the switchable dev identity is loopback-only.
    try {
      const progress = await forkInChunks(
        ids,
        target(),
        (next) => setStatus({ kind: "forking", progress: next }),
        prior,
        controller.signal,
      );
      setStatus({ kind: "done", progress });
    } catch (error) {
      if (controller.signal.aborted) return;
      if (!(error instanceof ForkChunkError)) throw error;
      // A definite refusal before anything landed goes back to the form, so the
      // user can fix the benchmark target instead of retrying it unchanged.
      // Reviewed (2026-09-30): a source-task refusal here is not a case to design
      // for; the principal: a task shown on the page is one that can be forked.
      if (error.refused && error.progress.forks.length === 0 && !error.progress.benchmark) {
        setFormError(error.message);
        setStatus({ kind: "choosing" });
      } else setStatus({ kind: "failed", error });
    } finally {
      void queryClient.invalidateQueries({ queryKey: customBenchmarkKeys.all(devUserId) });
      void queryClient.invalidateQueries({ queryKey: ["tasks", devUserId] });
    }
  }

  /** Forks every candidate once the chosen destination is ready. */
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setFormError(undefined);
    if (ready) void run(candidates.map((task) => task.id));
  }

  const progress =
    status.kind === "forking" || status.kind === "done"
      ? status.progress
      : status.kind === "failed"
        ? status.error.progress
        : null;
  const priorTarget = progress?.benchmark?.benchmarkId;
  const canRetry = !priorTarget || liveBenchmarks.some((item) => item.benchmarkId === priorTarget);

  /** Start a fresh choice for the uncommitted suffix, leaving earlier forks where they landed. */
  function chooseRemaining(error: ForkChunkError) {
    const remaining = candidates.slice(total - error.remaining.length);
    setCandidates(remaining);
    setFields({ ...EMPTY_BENCHMARK_FIELDS, ...prefillTaxonomy(remaining) });
    setBenchmarkId("");
    setChoice("none");
    setStatus({ kind: "choosing" });
  }

  const failedTasks =
    status.kind === "failed"
      ? candidates.filter((task) => status.error.message.includes(task.id))
      : [];
  const people = usePersonNames([...(progress?.forks ?? []), ...failedTasks].map((task) => task.org));

  return (
    <div
      role="dialog"
      aria-label="Fork tasks"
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
        <div className="mb-3 flex items-center gap-3">
          <h2 className="text-[15px] font-semibold">
            Fork {shown} {shown === 1 ? "task" : "tasks"}
          </h2>
          <div className="flex-1" />
          <Button variant="ghost" onClick={onClose}>
            Close
          </Button>
        </div>
        <p className="mb-4 font-mono text-[11px] text-muted">
          A fork is a private, runnable copy under your name. Nothing private is reviewed.
        </p>

        {status.kind === "resolving" ? (
          <p className="font-mono text-[11.5px] text-faint">loading tasks…</p>
        ) : status.kind === "resolve-failed" ? (
          <p role="alert" className="font-mono text-[11.5px] text-danger">
            {status.message}
          </p>
        ) : status.kind === "choosing" ? (
          <form className="grid gap-3" onSubmit={submit}>
            <fieldset className="grid gap-2">
              <legend className="section-label mb-1">Add to a benchmark?</legend>
              <label className="flex items-center gap-2 text-[12.5px]">
                <input
                  type="radio"
                  name="fork-target"
                  checked={choice === "none"}
                  onChange={() => setChoice("none")}
                />
                Fork only
              </label>
              <label className="flex items-center gap-2 text-[12.5px]">
                <input
                  type="radio"
                  name="fork-target"
                  checked={choice === "existing"}
                  disabled={liveBenchmarks.length === 0}
                  onChange={() => setChoice("existing")}
                />
                Add to one of my benchmarks
                {benchmarks.isSuccess && liveBenchmarks.length === 0 ? (
                  <span className="font-mono text-[10.5px] text-faint">(none yet)</span>
                ) : null}
              </label>
              {benchmarks.isError ? (
                <p role="alert" className="ml-6 flex items-center gap-2 font-mono text-[11px] text-danger">
                  Could not load your benchmarks.
                  <Button type="button" onClick={() => void benchmarks.refetch()}>
                    Retry
                  </Button>
                </p>
              ) : null}
              {choice === "existing" ? (
                <select
                  aria-label="Benchmark"
                  className="input ml-6 max-w-xs"
                  value={benchmarkId}
                  onChange={(event) => setBenchmarkId(event.target.value)}
                >
                  <option value="">Choose a benchmark…</option>
                  {liveBenchmarks.map((item) => (
                    <option key={item.benchmarkId} value={item.benchmarkId}>
                      {item.name} · {item.taskCount}
                    </option>
                  ))}
                </select>
              ) : null}
              <label className="flex items-center gap-2 text-[12.5px]">
                <input
                  type="radio"
                  name="fork-target"
                  checked={choice === "new"}
                  onChange={() => setChoice("new")}
                />
                New benchmark
              </label>
            </fieldset>
            {choice === "new" ? (
              <div className="rounded border border-border-soft p-3">
                <CustomBenchmarkFieldsEditor value={fields} onChange={setFields} />
              </div>
            ) : null}
            {formError ? (
              <p role="alert" className="font-mono text-[11.5px] text-danger">
                {formError}
              </p>
            ) : null}
            <div>
              <Button type="submit" variant="primary" disabled={!ready}>
                Fork {total} {total === 1 ? "task" : "tasks"}
              </Button>
            </div>
          </form>
        ) : null}

        {progress && status.kind !== "choosing" ? (
          <div className="grid gap-2">
            <p role="status" className="font-mono text-[11.5px]">
              {progress.forks.length} of {total} forked
              {status.kind === "forking" ? "…" : "."}
            </p>
            {status.kind === "failed" && !status.error.refused ? (
              <>
                <p role="alert" className="font-mono text-[11.5px] text-danger">
                  The server may have forked these tasks before the connection dropped;
                  check Evaluations before forking them again. ({status.error.message})
                </p>
                <Link href="/tasks?section=tasks&tab=forks" className="font-mono text-[11.5px] underline">
                  Open Evaluations
                </Link>
              </>
            ) : status.kind === "failed" ? (
              <>
                <p role="alert" className="font-mono text-[11.5px] text-danger">
                  {failedTasks.length > 0 ? (
                    <>
                      Could not fork{" "}
                      {failedTasks.map((task, index) => (
                        <Fragment key={task.id}>
                          {index > 0 ? ", " : ""}
                          <span title={rawTitle(task.org, task.name, people.data)}>
                            <OrgSlot org={task.org} people={people.data} />/{task.name}
                          </span>
                        </Fragment>
                      ))}
                      :{" "}
                    </>
                  ) : null}
                  <CreditRefusalText text={status.error.message} />
                </p>
                <div className="flex flex-wrap gap-2">
                  {canRetry ? (
                    <Button onClick={() => void run(status.error.remaining, status.error.progress)}>
                      Retry remaining
                    </Button>
                  ) : null}
                  {priorTarget ? (
                    <Button onClick={() => chooseRemaining(status.error)}>
                      Choose another destination
                    </Button>
                  ) : null}
                </div>
              </>
            ) : null}
            {status.kind === "done" || status.kind === "failed" ? (
              <ResultLink progress={progress} people={people.data} />
            ) : null}
          </div>
        ) : null}
      </section>
    </div>
  );
}

/** Links to the benchmark, the one fork, or Evaluations, by what was made. */
function ResultLink({
  progress,
  people,
}: {
  progress: ForkProgress;
  people: ReadonlyMap<string, PersonName> | undefined;
}) {
  const className = "font-mono text-[11.5px] underline";
  if (progress.benchmark) {
    return (
      <Link href={`/benchmarks/custom/${progress.benchmark.benchmarkId}`} className={className}>
        Open {progress.benchmark.name}
      </Link>
    );
  }
  const [only] = progress.forks;
  if (progress.forks.length === 1 && only) {
    return (
      <Link href={`/tasks/${only.id}`} className={className} title={rawTitle(only.org, only.name, people)}>
        Open <OrgSlot org={only.org} people={people} />/{only.name}
      </Link>
    );
  }
  return progress.forks.length > 0 ? (
    <Link href="/tasks?section=tasks&tab=forks" className={className}>
      Open Evaluations
    </Link>
  ) : null;
}
