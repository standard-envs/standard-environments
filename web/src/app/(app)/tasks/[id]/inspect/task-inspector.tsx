"use client";

import Link from "next/link";
import { useMemo } from "react";

import { FileTree } from "@/components/file-tree";
import { StateChip } from "@/components/state-chip";
import { UnavailablePanel } from "@/components/unavailable-panel";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import type { TaskInspection } from "@/data/dataset-client";
import { useTaskInspection, useTaskManifest } from "@/data/hooks";
import { useIdentity } from "@/lib/identity";
import { readTaskToml } from "@/lib/task-toml";

/**
 * A published task, read-only (SPEC §8.5 task explorer).
 *
 * Two reads, no writes. This deliberately does not reuse `/tasks/[id]`, which
 * `POST`s an authoring draft on mount and 404s for anyone browsing a benchmark
 * task they do not own — which is everyone this page exists for. The workbench
 * stays one click away for the people who can use it.
 */
export function TaskInspector({ taskId }: { taskId: string }) {
  const { identity, capabilities } = useIdentity();
  const inspection = useTaskInspection(taskId, identity.userId);
  const manifest = useTaskManifest(taskId, identity.userId);
  const task = inspection.data;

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
    <div className="grid h-full grid-rows-[auto_1fr] overflow-hidden">
      <div className="flex h-[37px] shrink-0 items-center gap-2.5 border-b border-border bg-panel px-3.5">
        <span className="text-[13px] text-muted">{task.org}</span>
        <span className="text-faint">/</span>
        <b className="font-mono text-[12.5px] font-medium">{task.name}</b>
        <span className="font-mono text-[10.5px] text-faint">v{task.version}</span>
        <StateChip state={task.state} />
        <Chip>{task.domain}</Chip>
        <Chip title={task.digest}>{task.digest.slice(0, 13)}…</Chip>
        <div className="flex-1" />
        <Link href={`/tasks/${task.id}`}>
          <Button variant="ghost">Open in workbench</Button>
        </Link>
        <Link href={`/tasks/${task.id}`} tabIndex={-1}>
          <Button
            variant="primary"
            disabled={!capabilities.canWrite}
            title={
              capabilities.canWrite
                ? "Launch this task from the workbench"
                : "Read-only identity — launching a run needs an authoring identity"
            }
          >
            ▸ Run
          </Button>
        </Link>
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
            trailing={`${task.criteria.criteria.length} · ${task.criteria.aggregation}`}
          />
          <Criteria task={task} />

          <PaneHeader label="Validity gate" trailing={task.gate?.outcome ?? "not run"} />
          <Gate task={task} />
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
            <Chip key={tag}>{tag}</Chip>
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
            : appSlugs.map((slug) => <Chip key={slug}>{slug}</Chip>)}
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
          key={criterion.id}
          className="border-b border-border-soft py-1.5 last:border-b-0"
        >
          <div className="flex items-center gap-2">
            <Chip tone={criterion.kind === "judge" ? "accent" : "neutral"}>
              {criterion.kind}
            </Chip>
            <span className="font-mono text-[11px] text-faint">
              weight {criterion.weight}
            </span>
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
