"use client";

import { Button, Card, Chip, Separator, Surface } from "@heroui/react";
import Link from "next/link";
import { useMemo } from "react";

import type { TaskInspectorViewProps } from "@/app/(app)/tasks/[id]/inspect/task-inspector";
import { FileTree } from "@/components/file-tree";
import { UnavailablePanel } from "@/components/unavailable-panel";
import type { TaskInspection, TaskRun, TaskRuns } from "@/data/dataset-client";
import { readTaskToml } from "@/lib/task-toml";
import { formatDuration, formatUsd } from "@/lib/utils";

import styles from "./hero-task-inspector-view.module.css";

export function HeroTaskInspectorView({ task, manifest, runs, capabilities }: TaskInspectorViewProps) {
  return (
    <div className={styles.root} data-ui-lab="heroui">
      <Surface className={styles.toolbar} variant="secondary">
        <span className={styles.muted}>{task.org}</span><span className={styles.muted}>/</span>
        <code className={styles.name}>{task.name}</code><span className={styles.muted}>v{task.version}</span>
        <Chip color={task.state === "accepted" ? "success" : "warning"} size="sm"><Chip.Label>{task.state}</Chip.Label></Chip>
        <Chip size="sm" variant="soft"><Chip.Label>{task.domain}</Chip.Label></Chip>
        <Chip size="sm" variant="tertiary" title={task.digest}><Chip.Label>{task.digest.slice(0, 13)}…</Chip.Label></Chip>
        <span className={styles.grow} />
        <Link href={`/tasks/${task.id}`}><Button variant="ghost" size="sm">Open in workbench</Button></Link>
        {capabilities.canWrite ? (
          <Link href={`/tasks/${task.id}`} title="Launch this task from the workbench"><Button variant="primary" size="sm">▶ Run</Button></Link>
        ) : (
          <span title="Read-only identity — launching a run needs an authoring identity"><Button isDisabled variant="primary" size="sm">▶ Run</Button></span>
        )}
      </Surface>
      <div className={styles.split}>
        <div className={styles.pane}><Instruction task={task} /><Environment task={task} /></div>
        <Separator orientation="vertical" className={styles.divider} />
        <div className={styles.pane}>
          <Section title="Files" meta="from the manifest">
            {manifest.isPending ? <Muted>loading…</Muted> : manifest.data ? <FileTree entries={manifest.data} /> : (
              <UnavailablePanel endpoint={`GET /tasks/${task.id}/tree`}>
                Every file in the bundle with its size, mode, and digest would appear here, read from the layer manifest without downloading anything.
              </UnavailablePanel>
            )}
          </Section>
          <Bundle task={task} /><Criteria task={task} /><Gate task={task} />
          <Section title="Runs" meta={runs.data ? `${runs.data.items.length} recorded` : "…"}>
            {runs.error ? <p role="alert" className={`${styles.pad} ${styles.danger}`}>{runs.error.message}</p> : runs.data ? <Runs runs={runs.data} /> : <Muted>loading…</Muted>}
          </Section>
        </div>
      </div>
    </div>
  );
}

function Section({ title, meta, children }: { title: string; meta: string; children: React.ReactNode }) {
  return <section><Surface className={styles.sectionHeader} variant="secondary"><h2>{title}</h2><span>{meta}</span></Surface>{children}</section>;
}

function Muted({ children }: { children: React.ReactNode }) { return <p className={`${styles.pad} ${styles.muted}`}>{children}</p>; }

function Instruction({ task }: { task: TaskInspection }) {
  return <Section title="Instruction" meta="instruction.md"><div className={styles.pad}><p className={styles.subtitle}>{task.title}</p>{task.instruction ? <Card className={styles.instruction} variant="secondary"><Card.Content><pre>{task.instruction}</pre></Card.Content></Card> : <Muted>This task carries no instruction text.</Muted>}{task.tags.length ? <div className={styles.chips}>{task.tags.map((tag) => <Chip key={tag} size="sm" variant="soft"><Chip.Label>{tag}</Chip.Label></Chip>)}</div> : null}</div></Section>;
}

function Environment({ task }: { task: TaskInspection }) {
  const { environment, mcpServers } = useMemo(() => readTaskToml(task.taskToml), [task.taskToml]);
  return <Section title="Environment" meta="task.toml"><Facts rows={[["image", environment.dockerImage ?? "—"], ["network", environment.networkMode ?? "—"], ["resources", `${environment.cpus ?? "—"} cpu · ${environment.memoryMb ?? "—"} MB${environment.storageMb ? ` · ${environment.storageMb} MB disk` : ""}`], ["apps", task.appSlugs.length ? task.appSlugs.join(", ") : "—"]]} /><div className={styles.pad}><h3 className={styles.kicker}>MCP servers</h3>{mcpServers.length ? <table className={styles.table}><tbody>{mcpServers.map((server) => <tr key={server.name}><th>{server.name}</th><td>{server.transport ?? "—"}</td><td>{[server.command, ...server.args].filter(Boolean).join(" ")}</td></tr>)}</tbody></table> : <Muted>This task declares none.</Muted>}<details className={styles.source}><summary>task.toml source</summary><pre>{task.taskToml}</pre></details></div></Section>;
}

function Facts({ rows }: { rows: readonly (readonly [string, React.ReactNode])[] }) { return <dl className={styles.facts}>{rows.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>; }

function Bundle({ task }: { task: TaskInspection }) {
  return <Section title="Bundle" meta="object storage"><Facts rows={[["content digest", task.digest], ["storage address", task.archiveDigest ?? "—"], ["archive", task.bundleUrl ? <a key="download" href={task.bundleUrl} className={styles.link}>download bundle</a> : "not stored — the row is indexed with no archive"]]} /></Section>;
}

function Criteria({ task }: { task: TaskInspection }) {
  return <Section title="Criteria" meta={`${task.criteria.criteria.length} · ${task.criteria.aggregation}`}>{task.criteria.criteria.length ? <div className={styles.rows}>{task.criteria.criteria.map((criterion) => <div key={criterion.id} className={styles.row}><div className={styles.chips}><Chip size="sm" color={criterion.kind === "judge" ? "accent" : "default"}><Chip.Label>{criterion.kind}</Chip.Label></Chip><span className={styles.muted}>weight {criterion.weight}{criterion.dimension ? ` · ${criterion.dimension}` : ""}</span></div><p className={styles.subtitle}>{criterion.statement}</p></div>)}</div> : <Muted>No criteria are projected for this task.</Muted>}</Section>;
}

function Gate({ task }: { task: TaskInspection }) {
  return <Section title="Validity gate" meta={task.gate?.outcome ?? "not run"}>{task.gate ? <Facts rows={[["outcome", task.gate.outcome], ["nop reward", task.gate.nopReward ?? "not run"], ["oracle reward", task.gate.oracleReward ?? "not run"], ["canary", task.gate.canaryPresent ? "present" : "absent"], ["schema", task.gate.schemaValid ? "valid" : "invalid"], ["quality", task.gate.qualityCheckPassed ? "passed" : "not passed"], ["checked", task.gate.checkedAt ?? "—"]]} /> : <Muted>The validity gate has not run against this version.</Muted>}</Section>;
}

function Runs({ runs }: { runs: TaskRuns }) {
  if (!runs.items.length) return <div className={styles.pad}><Muted>No runs are visible for this task.</Muted><p className={styles.muted}>Every run you are allowed to see would be listed here. <Link href="/runs" className={styles.link}>All runs</Link> shows them across every task.</p></div>;
  return <div className={styles.runBox}><Spread runs={runs.items} /><table className={styles.table}><thead><tr><th>Reward</th><th>Agent / model</th><th>Trace</th><th>Cost</th></tr></thead><tbody>{runs.items.map((run) => <tr key={run.trialId}><th><Link href={run.href} className={styles.link}>{run.reward === null ? "—" : run.reward.toFixed(2)}</Link></th><td><span className={styles.agent}>{run.agent}</span><span className={styles.runMeta}>{run.model ?? "no model"}{run.stepCount !== null ? ` · ${run.stepCount} steps` : ""}{run.toolCallCount !== null ? ` · ${run.toolCallCount} tool calls` : ""}{run.durationMs !== null ? ` · ${formatDuration(run.durationMs)}` : ""}</span></td><td><div className={styles.chips}>{run.exceptionType ? <Chip size="sm" color="warning"><Chip.Label>{run.exceptionType}</Chip.Label></Chip> : null}<Chip size="sm" variant="soft"><Chip.Label>{run.source === "corpus" ? "trajectory" : "metadata only"}</Chip.Label></Chip></div></td><td>{run.costUsd === null ? "—" : formatUsd(run.costUsd)}</td></tr>)}</tbody></table></div>;
}

function Spread({ runs }: { runs: readonly TaskRun[] }) {
  const scored = runs.filter((run) => run.reward !== null); if (scored.length < 2) return null;
  const passed = scored.filter((run) => (run.reward as number) >= 1).length; const partial = scored.filter((run) => (run.reward as number) > 0 && (run.reward as number) < 1).length;
  const label = passed === scored.length ? "all agents passed" : passed === 0 && partial === 0 ? "all agents failed" : "agents split";
  return <Chip className={styles.spread} size="sm" color={passed === scored.length ? "success" : passed === 0 && partial === 0 ? "danger" : "accent"}><Chip.Label>{label}</Chip.Label></Chip>;
}
