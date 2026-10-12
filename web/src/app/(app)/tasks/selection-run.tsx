"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { type ReactNode, useEffect, useRef, useState } from "react";

import {
  CustomBenchmarkForm,
  EMPTY_BENCHMARK_FIELDS,
} from "@/components/custom-benchmark-form";
import { Button } from "@/components/ui/button";
import {
  appendOwnedTasks,
  createCustomBenchmark,
  findExactBenchmark,
  prefillTaxonomy,
  type CustomBenchmark,
  type CustomBenchmarkFields,
  type TaskVersionRef,
} from "@/data/custom-benchmarks-client";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import type { CorpusTask } from "@/data/dataset-client";
import { customBenchmarkSource } from "@/data/run-groups-client";

import { BenchmarkRunLauncher, MAX_SUBSET_TASKS } from "../runs/benchmark-run-launcher";

type Step =
  | { readonly kind: "idle" }
  | { readonly kind: "finding" }
  | { readonly kind: "create"; readonly fields: CustomBenchmarkFields; readonly busy: boolean }
  /* The benchmark exists but the tasks did not join it; Add them retries the append. */
  | { readonly kind: "unfilled"; readonly benchmark: CustomBenchmark; readonly busy: boolean }
  | { readonly kind: "ready"; readonly benchmark: CustomBenchmark; readonly reused: boolean };

/** The name a selection's benchmark is offered under, editable before it is created. */
export function selectionBenchmarkName(count: number, today = new Date()): string {
  const day = today.toLocaleDateString("en-CA");
  return `Selection ${day} (${count} task${count === 1 ? "" : "s"})`;
}

/** An error's message, or the fallback when it is not an Error. */
function errorText(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}

/** Runs the selected task versions on a live benchmark holding exactly them, reused or
 * created and filled; a parent keys it by the selection, so a new one starts over. */
export function SelectionRun({
  devUserId,
  tasks,
  onClear,
  onBusyChange,
  canCreate,
  locked,
  actions,
}: {
  devUserId: string;
  tasks: readonly CorpusTask[];
  onClear: () => void;
  /** Told while a create, append or launch is in flight, so the parent holds the picks. */
  onBusyChange?: (busy: boolean) => void;
  /** False for an identity that cannot write: an exact match still runs, none is made. */
  canCreate: boolean;
  /** True while another create on the page is in flight: no find, create or append
   * retry starts until it ends. */
  locked: boolean;
  /** Other things to do with the selection, shown beside Clear (Analyze). */
  actions?: ReactNode;
}) {
  const queryClient = useQueryClient();
  const [step, setStep] = useState<Step>({ kind: "idle" });
  const [launching, setLaunching] = useState(false);
  // A selection changed mid-request would unmount this: an empty benchmark, a lost launch.
  const busy = ((step.kind === "create" || step.kind === "unfilled") && step.busy) || launching;
  useEffect(() => {
    onBusyChange?.(busy);
  }, [busy, onBusyChange]);
  useEffect(() => () => onBusyChange?.(false), [onBusyChange]);
  const [error, setError] = useState<string>();
  const controller = useRef<AbortController | undefined>(undefined);
  useEffect(() => () => controller.current?.abort(), []);
  const versions: TaskVersionRef[] = tasks.map((task) => ({ taskId: task.id, digest: task.digest }));
  const count = tasks.length;
  // Never cut to fit: a run over fewer tasks than are ticked would be the wrong run.
  const over = count - MAX_SUBSET_TASKS;

  /** A fresh signal for the next request, aborting any earlier one. */
  function nextSignal(): AbortSignal {
    controller.current?.abort();
    controller.current = new AbortController();
    return controller.current.signal;
  }

  /** Reuses an exact-match benchmark, or offers to create one for the selection. */
  async function configure() {
    const signal = nextSignal();
    setError(undefined);
    setStep({ kind: "finding" });
    try {
      // A failed match ends with an error, never a create that could duplicate one.
      const found = await findExactBenchmark(versions, signal);
      if (signal.aborted) return;
      if (found) {
        setStep({ kind: "ready", benchmark: found, reused: true });
        return;
      }
      if (!canCreate) {
        setStep({ kind: "idle" });
        setError("No benchmark of yours holds exactly these versions, and this identity cannot create one.");
        return;
      }
      setStep({
        kind: "create",
        busy: false,
        fields: {
          ...EMPTY_BENCHMARK_FIELDS,
          name: selectionBenchmarkName(count),
          ...prefillTaxonomy(tasks),
        },
      });
    } catch (failure) {
      if (signal.aborted) return;
      setError(errorText(failure, "Could not read your benchmarks"));
      setStep({ kind: "idle" });
    }
  }

  /** Adds the selection to *benchmark* in selection order, then opens the launcher. */
  async function fill(benchmark: CustomBenchmark, signal: AbortSignal) {
    try {
      const filled = await appendOwnedTasks(benchmark.benchmarkId, versions, signal);
      if (signal.aborted) return;
      setStep({ kind: "ready", benchmark: filled, reused: false });
    } catch (failure) {
      if (signal.aborted) return;
      setError(
        `Created ${benchmark.name}, but its tasks were not added: ${errorText(
          failure,
          "request failed",
        )}`,
      );
      setStep({ kind: "unfilled", benchmark, busy: false });
    } finally {
      void queryClient.invalidateQueries({ queryKey: customBenchmarkKeys.all(devUserId) });
    }
  }

  /** Creates the benchmark; a refusal shows under the form and nothing is added. */
  async function create(fields: CustomBenchmarkFields) {
    const signal = nextSignal();
    setError(undefined);
    setStep({ kind: "create", fields, busy: true });
    let benchmark: CustomBenchmark;
    try {
      benchmark = await createCustomBenchmark(fields, signal);
    } catch (failure) {
      if (signal.aborted) return;
      setError(errorText(failure, "Create request failed"));
      setStep({ kind: "create", fields, busy: false });
      return;
    }
    await fill(benchmark, signal);
  }

  return (
    <section aria-label="Run selection" className="surface-card mb-4 grid gap-3 p-4">
      <div className="flex flex-wrap items-center gap-2">
        <span className="section-label">Selected</span>
        <span className="font-mono text-[11.5px] text-muted">
          {count} task version{count === 1 ? "" : "s"}
        </span>
        <Button
          size="sm"
          variant="primary"
          disabled={count === 0 || over > 0 || locked || step.kind !== "idle"}
          onClick={() => void configure()}
        >
          {step.kind === "finding" ? "Checking your benchmarks…" : `Configure run (${count})`}
        </Button>
        <Button size="sm" variant="ghost" disabled={busy} onClick={onClear}>
          Clear selection
        </Button>
        {actions}
      </div>
      {over > 0 ? (
        <p role="alert" className="font-mono text-[11.5px] text-danger">
          A run holds at most {MAX_SUBSET_TASKS} tasks; untick {over} to configure it.
        </p>
      ) : null}
      {step.kind === "create" ? (
        <div className="grid max-w-xl gap-2">
          <p className="font-mono text-[11px] text-muted">
            No benchmark of yours holds exactly these versions, so one is created for them.
            It stays in My benchmarks for Run again and Rounds.
          </p>
          <CustomBenchmarkForm
            value={step.fields}
            onChange={(fields) => setStep({ kind: "create", fields, busy: false })}
            onSubmit={(fields) => void create(fields)}
            onCancel={() => setStep({ kind: "idle" })}
            submitLabel={step.busy ? "Creating…" : "Create and configure run"}
            busy={step.busy || locked}
            error={error}
          />
        </div>
      ) : error ? (
        <p role="alert" className="font-mono text-[11.5px] text-danger">
          {error}
        </p>
      ) : null}
      {step.kind === "unfilled" ? (
        <div className="flex items-center gap-2">
          <Button
            size="sm"
            disabled={step.busy || locked}
            onClick={() => {
              const signal = nextSignal();
              setError(undefined);
              setStep({ ...step, busy: true });
              void fill(step.benchmark, signal);
            }}
          >
            Add the tasks
          </Button>
          <Link
            href={`/benchmarks/custom/${step.benchmark.benchmarkId}`}
            className="font-mono text-[11.5px] text-accent underline"
          >
            Open {step.benchmark.name}
          </Link>
        </div>
      ) : null}
      {step.kind === "ready" ? (
        <div className="grid gap-2">
          <p className="font-mono text-[11px] text-muted">
            {step.reused ? "Runs as your benchmark " : "Created "}
            <Link
              href={`/benchmarks/custom/${step.benchmark.benchmarkId}`}
              className="text-accent underline"
            >
              {step.benchmark.name}
            </Link>
            {step.reused ? ", which holds exactly these versions." : " for these versions."}
          </p>
          {/* Another create's navigation would drop a launch started under it. */}
          <fieldset disabled={locked} className="contents">
            <BenchmarkRunLauncher
              source={customBenchmarkSource(step.benchmark.benchmarkId)}
              devUserId={devUserId}
              // By id, never "all": a benchmark changed since the match is refused, not run.
              taskSelection={{ mode: "subset", taskIds: tasks.map((task) => task.id) }}
              selectedTaskCount={count}
              totalTaskCount={count}
              onLaunchingChange={setLaunching}
            />
          </fieldset>
        </div>
      ) : null}
    </section>
  );
}
