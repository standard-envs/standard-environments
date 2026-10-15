"use client";

import Link from "next/link";
import { useMemo, type ComponentType } from "react";

import { FileTree } from "@/components/file-tree";
import { StateChip } from "@/components/state-chip";
import { UnavailablePanel } from "@/components/unavailable-panel";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import type { TaskInspection, TaskRun, TaskRuns } from "@/data/dataset-client";
import { useTaskInspection, useTaskManifest, useTaskRuns } from "@/data/hooks";
import { aggregationLabel, criterionKey, criterionShowsWeight } from "@/lib/criterion-key";
import { useIdentity } from "@/lib/identity";
import { readTaskToml } from "@/lib/task-toml";
import { displayModelName } from "@/lib/self-hosted";
import { retainedCostLabel } from "@/lib/retained-metrics";
import { cn, formatDuration } from "@/lib/utils";
import type { ModuleCapabilities } from "@/modules/types";

import { HeroTaskInspectorView } from "./hero-task-inspector-view";

export interface TaskInspectorViewProps {
  readonly initialFile?: string;
  readonly task: TaskInspection;
  readonly devUserId: string;
  readonly manifest: ReturnType<typeof useTaskManifest>;
  readonly runs: ReturnType<typeof useTaskRuns>;
  readonly capabilities: ModuleCapabilities;
}

interface TaskInspectorControllerProps {
  readonly initialFile?: string;
  readonly taskId: string;
  readonly View: ComponentType<TaskInspectorViewProps>;
}

/**
 * A published task, read-only (SPEC §8.5 task explorer).
 *
 * Two reads, no writes. This deliberately does not reuse `/tasks/[id]`, which
 * `POST`s an authoring draft on mount and 404s for anyone browsing a benchmark
 * task they do not own — which is everyone this page exists for. The workbench
 * stays one click away for the people who can use it.
 */
export function TaskInspector({ taskId, initialFile }: { taskId: string; initialFile?: string }) {
  return <TaskInspectorController taskId={taskId} initialFile={initialFile} View={HeroTaskInspectorView} />;
}

/** One data and permission contract for task-inspector renderers.
 * Views may change chrome, never data or viewer permissions. */
export function TaskInspectorController({
  taskId,
  initialFile,
  View,
}: TaskInspectorControllerProps) {
  const { identity, capabilities } = useIdentity();
  const inspection = useTaskInspection(taskId, identity.userId);
  const manifest = useTaskManifest(taskId, identity.userId);
  const task = inspection.data;
  // Gated on the inspection, because matching corpus trials needs the digest.
  const runs = useTaskRuns(
    taskId,
    task?.digest ?? null,
    identity.userId,
    task !== undefined,
  );

  if (inspection.error) {
    return (
      <p role="alert" className="p-4 font-mono text-[12px] text-err">
        Failed to load task: {inspection.error.message}
      </p>
    );
  }
  if (!task) {
    return <p className="p-4 font-mono text-[11.5px] text-faint">loading task…</p>;
  }

  return (
    <View
      initialFile={initialFile}
      task={task}
      devUserId={identity.userId}
      manifest={manifest}
      runs={runs}
      capabilities={capabilities}
    />
  );
}

export function TaskInspectorView({
  task,
  manifest,
  runs,
  capabilities,
}: TaskInspectorViewProps) {
  return (
    <div className="grid h-full grid-rows-[auto_1fr] overflow-hidden">
      <div className="workspace-header flex h-[45px] shrink-0 items-center gap-2.5 px-3.5">
        <span className="text-[13px] text-muted">{task.org}</span>
        <span className="text-faint">/</span>
        <b className="font-mono text-[12.5px] font-medium">{task.name}</b>
        <span className="font-mono text-[10.5px] text-faint">v{task.version}</span>
        <StateChip state={task.state} provenance={task.provenance} />
        {task.domain ? (
          <Chip tone="taxonomy">Domain · {task.domain}</Chip>
        ) : null}
        {task.category ? (
          <Chip tone="taxonomy">Category · {task.category}</Chip>
        ) : null}
        <Chip title={task.digest}>{task.digest.slice(0, 13)}…</Chip>
        <div className="flex-1" />
        <Link href={`/tasks/${task.id}`}>
          <Button variant="ghost">Open in workbench</Button>
        </Link>
        {/* Not a disabled button inside a link: `disabled` sets
            `pointer-events-none` on the button, so the click lands on the
            anchor and navigates anyway — the control looks inert and is not.
            The disabled state is a plain button with no anchor around it. */}
        {capabilities.canWrite ? (
          <Link href={`/tasks/${task.id}`}>
            <Button variant="primary" title="Launch this task from the workbench">
              ▸ Run
            </Button>
          </Link>
        ) : (
          <Button
            variant="primary"
            disabled
            title="Read-only identity — launching a run needs an authoring identity"
          >
            ▸ Run
          </Button>
        )}
      </div>

      <div className="grid min-h-0 grid-cols-1 overflow-hidden lg:grid-cols-[minmax(360px,1fr)_1px_minmax(400px,1.1fr)]">
        <section className="min-h-0 overflow-y-auto">
          <Instruction task={task} />
          <Environment taskToml={task.taskToml} appSlugs={task.appSlugs} />
        </section>

        <div className="hidden bg-border lg:block" />

        <section className="min-h-0 overflow-y-auto border-t border-border lg:border-t-0">
          <PaneHeader label="Files" trailing="from the manifest" />
          {manifest.isPending ? (
            <p className="p-3.5 font-mono text-[11.5px] text-faint">loading…</p>
          ) : manifest.data ? (
            <FileTree entries={manifest.data} />
          ) : (
            <UnavailablePanel endpoint={`GET /tasks/${task.id}/tree`}>
              Every file in the bundle with its size, mode, and digest would
              appear here, read from the layer manifest without downloading
              anything. The draft analogue already exists at{" "}
              <code>GET /authoring/drafts/{"{id}"}/tree</code>.
            </UnavailablePanel>
          )}

          <PaneHeader label="Bundle" trailing="object storage" />
          <dl className="grid grid-cols-[120px_1fr] gap-x-3 gap-y-1 px-3.5 py-2 font-mono text-[11.5px]">
            <dt className="text-faint">content digest</dt>
            <dd className="break-all">{task.digest}</dd>
            <dt className="text-faint">storage address</dt>
            <dd className="break-all">{task.archiveDigest ?? "—"}</dd>
            <dt className="text-faint">archive</dt>
            <dd>
              {task.bundleUrl ? (
                <a
                  className="text-accent underline"
                  href={task.bundleUrl}
                  rel="noreferrer"
                >
                  download bundle
                </a>
              ) : (
                <span className="text-faint">
                  not stored — the row is indexed with no archive
                </span>
              )}
            </dd>
          </dl>

          <PaneHeader
            label="Criteria"
            trailing={`${task.criteria.criteria.length} · ${aggregationLabel(task.criteria.aggregation)}`}
          />
          <Criteria task={task} />

          <PaneHeader label="Validity gate" trailing={task.gate?.outcome ?? "not run"} />
          <Gate task={task} />

          <PaneHeader
            label="Runs"
            trailing={runs.data ? `${runs.data.items.length} recorded` : "…"}
          />
          {runs.error ? (
            <p role="alert" className="px-3.5 py-2 font-mono text-[11.5px] text-err">
              {runs.error.message}
            </p>
          ) : runs.data ? (
            <Runs runs={runs.data} />
          ) : (
            <p className="px-3.5 py-2 font-mono text-[11.5px] text-faint">loading…</p>
          )}
        </section>
      </div>
    </div>
  );
}

function PaneHeader({ label, trailing }: { label: string; trailing: string }) {
  return (
    <div className="flex h-[37px] items-center gap-2 border-y border-border bg-panel px-3">
      <span className="section-label">{label}</span>
      <div className="flex-1" />
      <span className="font-mono text-[11px] text-faint">{trailing}</span>
    </div>
  );
}

function Instruction({ task }: { task: TaskInspection }) {
  return (
    <>
      <PaneHeader label="Instruction" trailing="instruction.md" />
      <p className="px-3.5 pt-2.5 text-[13px] text-muted">{task.title}</p>
      {task.instruction ? (
        <pre className="max-h-[420px] overflow-auto whitespace-pre-wrap px-3.5 py-2 font-mono text-[12px] leading-relaxed">
          {task.instruction}
        </pre>
      ) : (
        <p className="px-3.5 py-2 font-mono text-[11.5px] text-faint">
          This task carries no instruction text.
        </p>
      )}
      {task.tags.length > 0 ? (
        <div className="flex flex-wrap gap-1 px-3.5 pb-3">
          {task.tags.map((tag) => (
            <Chip key={tag} tone="taxonomy">
              {tag}
            </Chip>
          ))}
        </div>
      ) : null}
    </>
  );
}

function Environment({
  taskToml,
  appSlugs,
}: {
  taskToml: string;
  appSlugs: readonly string[];
}) {
  const facts = useMemo(() => readTaskToml(taskToml), [taskToml]);
  const { environment, mcpServers } = facts;

  return (
    <>
      <PaneHeader label="Environment" trailing="task.toml" />
      <dl className="grid grid-cols-[120px_1fr] gap-x-3 gap-y-1 px-3.5 py-2 font-mono text-[11.5px]">
        <dt className="text-faint">image</dt>
        <dd className="break-all">{environment.dockerImage ?? "—"}</dd>
        <dt className="text-faint">network</dt>
        <dd>{environment.networkMode ?? "—"}</dd>
        <dt className="text-faint">resources</dt>
        <dd>
          {environment.cpus ?? "—"} cpu · {environment.memoryMb ?? "—"} MB
          {environment.storageMb ? ` · ${environment.storageMb} MB disk` : ""}
        </dd>
        <dt className="text-faint">apps</dt>
        <dd className="flex flex-wrap gap-1">
          {appSlugs.length === 0
            ? "—"
            : appSlugs.map((slug) => (
                <Chip key={slug} tone="tool">
                  {slug}
                </Chip>
              ))}
        </dd>
      </dl>

      <div className="px-3.5 pb-2">
        <span className="section-label">MCP servers</span>
        {mcpServers.length === 0 ? (
          <p className="mt-1 font-mono text-[11.5px] text-faint">
            This task declares none.
          </p>
        ) : (
          <table className="mt-1 w-full border-collapse text-[11.5px]">
            <tbody>
              {mcpServers.map((server) => (
                <tr key={server.name} className="border-b border-border-soft">
                  <td className="py-1 font-mono font-medium">{server.name}</td>
                  <td className="py-1 font-mono text-muted">
                    {server.transport ?? "—"}
                  </td>
                  <td className="py-1 font-mono text-faint">
                    {[server.command, ...server.args].filter(Boolean).join(" ")}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      <details className="px-3.5 pb-4">
        <summary className="cursor-pointer font-mono text-[11.5px] text-faint">
          task.toml source
        </summary>
        <pre className="mt-1.5 max-h-[320px] overflow-auto rounded-[var(--radius)] border border-border bg-elev p-2.5 font-mono text-[11.5px] leading-relaxed">
          {taskToml}
        </pre>
      </details>
    </>
  );
}

/** Render task criteria with each row’s supported weight visibility. */
function Criteria({ task }: { task: TaskInspection }) {
  if (task.criteria.criteria.length === 0) {
    return (
      <p className="px-3.5 py-2 font-mono text-[11.5px] text-faint">
        No criteria are projected for this task.
      </p>
    );
  }
  return (
    <ul className="px-3.5 py-2">
      {task.criteria.criteria.map((criterion) => (
        <li
          key={criterionKey(criterion)}
          className="border-b border-border-soft py-1.5 last:border-b-0"
        >
          <div className="flex items-center gap-2">
            <Chip tone={criterion.kind === "judge" ? "accent" : "neutral"}>
              {criterion.kind}
            </Chip>
            {criterionShowsWeight(criterion, task.criteria.aggregation) ? <span className="font-mono text-[11px] text-faint">
              weight {criterion.weight}
            </span> : null}
            {criterion.dimension ? (
              <span className="font-mono text-[11px] text-faint">
                {criterion.dimension}
              </span>
            ) : null}
          </div>
          <p className="mt-0.5 text-[12.5px] text-muted">{criterion.statement}</p>
        </li>
      ))}
    </ul>
  );
}

function Gate({ task }: { task: TaskInspection }) {
  const { gate } = task;
  if (!gate) {
    return (
      <p className="px-3.5 py-2 font-mono text-[11.5px] text-faint">
        The validity gate has not run against this version.
      </p>
    );
  }
  return (
    <dl className="grid grid-cols-[120px_1fr] gap-x-3 gap-y-1 px-3.5 py-2 pb-4 font-mono text-[11.5px]">
      <dt className="text-faint">outcome</dt>
      <dd className={gate.passed ? "text-ok" : "text-warn"}>{gate.outcome}</dd>
      {/* Null is not zero: a check that never ran must not be drawn as a
          failing 0.0 (SPEC §8.4b, R9). */}
      <dt className="text-faint">nop reward</dt>
      <dd>{gate.nopReward ?? "not run"}</dd>
      <dt className="text-faint">oracle reward</dt>
      <dd>{gate.oracleReward ?? "not run"}</dd>
      <dt className="text-faint">canary</dt>
      <dd>{gate.canaryPresent ? "present" : "absent"}</dd>
      <dt className="text-faint">schema</dt>
      <dd>{gate.schemaValid ? "valid" : "invalid"}</dd>
      <dt className="text-faint">quality</dt>
      <dd>{gate.qualityCheckPassed ? "passed" : "not passed"}</dd>
      <dt className="text-faint">checked</dt>
      <dd>{gate.checkedAt ?? "—"}</dd>
    </dl>
  );
}

/**
 * Every run recorded against this task, and the trace each one opens.
 *
 * The row is `bench-index.tsx`'s, deliberately — score, agent over
 * model/steps/tool-calls/duration, exception chip, right-aligned cost — because
 * that is the surface this hierarchy extends and a reader should not have to
 * learn a second shape for the same fact.
 */
function Runs({ runs }: { runs: TaskRuns }) {
  if (runs.items.length === 0) {
    return (
      <div className="px-3.5 py-2 pb-4">
        <p className="font-mono text-[11.5px] text-faint">
          No runs are visible for this task.
        </p>
        {/* This used to add "GET /trials returns only trials you submitted",
            which stopped being true when trial visibility became
            own-OR-benchmark (`services/visibility.py`) — the rule the
            principal restated on 2026-08-27: own runs always, plus everyone's
            runs on a PUBLIC task, and nothing from a private or unpublished
            one. A private task's runs by other people are still withheld, and
            no empty list can tell that apart from "never run", so the page
            claims neither. */}
        <p className="mt-1 text-[12px] leading-relaxed text-faint">
          Every run of this task you are allowed to see would be listed here —
          your own, plus everyone&apos;s if this task is public.{" "}
          <Link href="/runs" className="underline">
            All runs
          </Link>{" "}
          shows them across every task.
        </p>
      </div>
    );
  }

  return (
    <div className="pb-4">
      <div className="flex items-center gap-2 px-3.5 py-1.5">
        <Spread runs={runs.items} />
      </div>
      <ul>
        {runs.items.map((run) => (
          <li key={run.trialId} className="border-b border-border-soft last:border-b-0">
            <Link
              href={run.href}
              className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3.5 py-2.5 hover:bg-elev"
            >
              <span
                className={cn(
                  "w-[42px] shrink-0 font-mono text-[13px] font-semibold",
                  rewardTone(run.reward),
                )}
              >
                {/* A void trial gets a dash, never a zero. */}
                {run.reward === null ? "—" : run.reward.toFixed(2)}
              </span>

              <span className="min-w-0 flex-1">
                <span className="block text-[12.5px]">{run.agent}</span>
                <span className="block font-mono text-[10.5px] text-faint">
                  {displayModelName(run.model) ?? "no model"}
                  {run.stepCount !== null ? ` · ${run.stepCount} steps` : ""}
                  {run.toolCallCount !== null
                    ? ` · ${run.toolCallCount} tool calls`
                    : ""}
                  {run.durationMs !== null
                    ? ` · ${formatDuration(run.durationMs)}`
                    : ""}
                </span>
              </span>

              {run.exceptionType ? (
                <Chip tone="warn">{run.exceptionType}</Chip>
              ) : null}
              {/* A corpus row opens a real trajectory; an API row opens the
                  trial review, whose transcript is empty until the trial API
                  serves ATIF. Naming the source is how the reader knows. */}
              <Chip>{run.source === "corpus" ? "trajectory" : "metadata only"}</Chip>

              <span className="shrink-0 font-mono text-[11px] text-muted">
                {retainedCostLabel(run.costUsd, run.retainedMetrics, "—")}
              </span>
            </Link>
          </li>
        ))}
      </ul>
    </div>
  );
}

/**
 * Reward is three-state, not two.
 *
 * APEX criteria aggregate as `weighted_mean`, so a score strictly between 0 and
 * 1 is a legitimate partial result — an agent that satisfied some criteria and
 * missed others. Painting it red said "failed" about a run that did real work.
 * `bench-index.tsx` keeps its own two-state convention deliberately; this is a
 * different surface reading a different corpus.
 */
function rewardTone(reward: number | null): string {
  if (reward === null) return "text-faint";
  if (reward >= 1) return "text-ok";
  return reward > 0 ? "text-warn" : "text-err";
}

/**
 * The one-glance reason a run list is worth opening.
 *
 * "Both agents failed" and "the agents split" are completely different
 * findings, and naming the difference sends the reader into the trace already
 * asking the right question.
 *
 * A partial score is excluded from the all-failed claim: one agent scoring 0.6
 * and another 0.0 is a split, and calling that "all agents failed" would be a
 * false statement about the 0.6.
 */
function Spread({ runs }: { runs: readonly TaskRun[] }) {
  const scored = runs.filter((run) => run.reward !== null);
  if (scored.length < 2) return null;
  const passed = scored.filter((run) => (run.reward as number) >= 1).length;
  const partial = scored.filter(
    (run) => (run.reward as number) > 0 && (run.reward as number) < 1,
  ).length;
  if (passed === scored.length) return <Chip tone="ok">all agents passed</Chip>;
  if (passed === 0 && partial === 0) {
    return <Chip tone="err">all agents failed</Chip>;
  }
  return <Chip tone="accent">agents split</Chip>;
}
