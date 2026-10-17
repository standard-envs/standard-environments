"use client";

import { Accordion, Button, Card, Chip, EmptyState, Surface, Tabs } from "@heroui/react";
import {
  Activity,
  Archive,
  ArrowUpRight,
  Box,
  ChevronDown,
  CircleDollarSign,
  Clock3,
  Download,
  FileCode2,
  Files,
  FolderTree,
  Gauge,
  Layers3,
  Play,
  Search,
  ServerCog,
  ShieldCheck,
  Sparkles,
  TerminalSquare,
  XCircle,
} from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useMemo, useState } from "react";

import type { TaskInspectorViewProps } from "@/app/(app)/tasks/[id]/inspect/task-inspector";
import { FileTree } from "@/components/file-tree";
import { TrialAnalysisControl } from "@/components/trial-analysis-control";
import { UnavailablePanel } from "@/components/unavailable-panel";
import type { GateCheck, QualityCheckCriterion } from "@/contracts";
import type { ManifestEntry, TaskInspection, TaskRun, TaskRuns } from "@/data/dataset-client";
import { useTaskFile } from "@/data/hooks";
import { aggregationLabel, criterionKey, criterionShowsWeight } from "@/lib/criterion-key";
import { TaskTomlPanel } from "@/components/task-toml-panel";
import { readTaskToml } from "@/lib/task-toml";
import { displayModelName } from "@/lib/self-hosted";
import { retainedCostLabel, retainedRunCostsLabel } from "@/lib/retained-metrics";
import { formatBytes, formatDuration } from "@/lib/utils";

import styles from "./hero-task-inspector-view.module.css";

export function HeroTaskInspectorView({ initialFile,
  task,
  devUserId,
  manifest,
  runs,
  capabilities,
}: TaskInspectorViewProps) {
  const router = useRouter();
  const taskToml = useMemo(() => readTaskToml(task.taskToml), [task.taskToml]);
  const fileCount = manifest.data?.filter((entry) => !entry.directory).length;
  const runDisabledReason = capabilities.canWrite
    ? undefined
    : "Read-only identity — launching a run needs an authoring identity";

  return (
    <div className={styles.root} data-task-inspector="heroui">
      <header className={styles.hero}>
        <div className={styles.heroGlow} aria-hidden="true" />
        <div className={styles.heroGrid} aria-hidden="true" />
        <div className={styles.heroTopline}>
          <div className={styles.eyebrow}>
            <span className={styles.liveDot} /> Published task intelligence
            <span className={styles.eyebrowDivider} /> live bundle
          </div>
          <div className={styles.actions}>
            <Button variant="secondary" size="sm" onPress={() => router.push(`/tasks/${task.id}`)}>
              Open workbench <ArrowUpRight size={14} />
            </Button>
            <span title={runDisabledReason}>
              <Button
                variant="primary"
                size="sm"
                isDisabled={!capabilities.canWrite}
                onPress={() => router.push(`/tasks/${task.id}`)}
                aria-label="Run task"
                aria-describedby={runDisabledReason ? "run-task-disabled-reason" : undefined}
              >
                <Play size={13} fill="currentColor" /> Run task
              </Button>
            </span>
            {runDisabledReason ? (
              <span id="run-task-disabled-reason" className="sr-only">
                {runDisabledReason}
              </span>
            ) : null}
          </div>
        </div>

        <div className={styles.heroBody}>
          <div className={styles.identity}>
            <div className={styles.slugline}><span>{task.org}</span><span>/</span><strong>{task.name}</strong></div>
            <h1>{task.title}</h1>
            <div className={styles.heroChips}>
              {task.provenance !== "benchmark_reference" ? (
                <Chip color={task.state === "accepted" ? "success" : "warning"} size="sm">
                  <Chip.Label>{task.state}</Chip.Label>
                </Chip>
              ) : null}
              <Chip color="accent" variant="soft" size="sm"><Chip.Label>{task.provenance.replaceAll("_", " ")}</Chip.Label></Chip>
              {task.tags.slice(0, 4).map((tag) => <Chip key={tag} variant="tertiary" size="sm"><Chip.Label>{tag}</Chip.Label></Chip>)}
              {task.tags.length > 4 ? <Chip variant="tertiary" size="sm"><Chip.Label>+{task.tags.length - 4}</Chip.Label></Chip> : null}
            </div>
          </div>
          <div className={styles.signalGrid}>
            <Signal icon={<Box size={15} />} label="Domain" value={task.domain ?? "—"} />
            <Signal icon={<Layers3 size={15} />} label="Version" value={`v${task.version}`} />
            <Signal icon={<Files size={15} />} label="Bundle" value={fileCount === undefined ? "…" : `${fileCount} files`} />
            <Signal icon={<Activity size={15} />} label="Runs" value={runs.data ? String(runs.data.items.length) : "…"} />
          </div>
        </div>
        <div className={styles.digestRail}><span>CONTENT ADDRESS</span><code>{task.digest}</code><span className={styles.digestPulse} aria-hidden="true" /></div>
      </header>

      <Tabs className={styles.tabs} defaultSelectedKey={initialFile ? "files" : "overview"} variant="secondary">
        <Tabs.ListContainer className={styles.tabBar}>
          <Tabs.List aria-label="Task inspector sections" className={styles.tabList}>
            <Tabs.Tab id="overview"><Sparkles size={15} /> Overview <Tabs.Indicator /></Tabs.Tab>
            <Tabs.Tab id="files"><FolderTree size={15} /> Files <TabCount>{fileCount}</TabCount><Tabs.Indicator /></Tabs.Tab>
            <Tabs.Tab id="evaluation"><ShieldCheck size={15} /> Evaluation <TabCount>{task.criteria.criteria.length}</TabCount><Tabs.Indicator /></Tabs.Tab>
            <Tabs.Tab id="runs"><Activity size={15} /> Runs <TabCount>{runs.data?.items.length}</TabCount><Tabs.Indicator /></Tabs.Tab>
          </Tabs.List>
        </Tabs.ListContainer>
        <Tabs.Panel id="overview" className={styles.panel}><Overview task={task} devUserId={devUserId} environment={taskToml.environment} mcpServers={taskToml.mcpServers} /></Tabs.Panel>
        <Tabs.Panel id="files" className={styles.panel}><FilesWorkspace initialFile={initialFile} task={task} manifest={manifest} devUserId={devUserId} /></Tabs.Panel>
        <Tabs.Panel id="evaluation" className={styles.panel}><EvaluationWorkspace task={task} /></Tabs.Panel>
        <Tabs.Panel id="runs" className={styles.panel}><RunsWorkspace runs={runs} devUserId={devUserId} /></Tabs.Panel>
      </Tabs>
    </div>
  );
}

function Signal({ icon, label, value }: { icon: React.ReactNode; label: string; value: string }) {
  return <div className={styles.signal}><span className={styles.signalIcon}>{icon}</span><span><small>{label}</small><strong>{value}</strong></span></div>;
}

function TabCount({ children }: { children: React.ReactNode }) {
  return children === undefined ? null : <span className={styles.tabCount}>{children}</span>;
}

/** The inspector's overview tab: the instruction, environment facts and the read-only task.toml. */
function Overview({ task, devUserId, environment, mcpServers }: { task: TaskInspection; devUserId: string; environment: ReturnType<typeof readTaskToml>["environment"]; mcpServers: ReturnType<typeof readTaskToml>["mcpServers"] }) {
  return (
    <div className={styles.overviewGrid}>
      <section className={styles.instructionColumn}>
        <SectionIntro number="01" eyebrow="Primary brief" title="What the agent must accomplish" description="The canonical instruction shipped inside this task bundle." />
        <Card className={styles.instructionCard} variant="secondary">
          <Card.Header className={styles.cardHeader}><div><FileCode2 size={17} /><Card.Title>instruction.md</Card.Title></div><Chip color="accent" variant="soft" size="sm"><Chip.Label>source of truth</Chip.Label></Chip></Card.Header>
          <Card.Content className={styles.instructionContent}>{task.instruction ? <pre>{task.instruction}</pre> : <EmptyCopy icon={<FileCode2 />} title="No instruction text" body="This bundle does not carry an instruction.md body." />}</Card.Content>
        </Card>
      </section>

      <aside className={styles.contextRail}>
        <Card className={styles.runtimeCard} variant="secondary">
          <Card.Header className={styles.railHeader}><div><TerminalSquare size={17} /><Card.Title>Runtime profile</Card.Title></div><span className={styles.online}>configured</span></Card.Header>
          <Card.Content><dl className={styles.factList}>
            <Fact label="Container image" value={environment.dockerImage ?? "—"} />
            <Fact label="Network" value={environment.networkMode ?? "—"} />
            <Fact label="Compute" value={`${environment.cpus ?? "—"} CPU · ${environment.memoryMb ?? "—"} MB`} />
            <Fact label="Storage" value={environment.storageMb ? `${environment.storageMb} MB` : "—"} />
            <Fact label="Applications" value={task.appSlugs.length ? `${task.appSlugs.length} connected` : "None"} />
          </dl></Card.Content>
        </Card>

        <Accordion className={styles.accordion} variant="surface">
          <Accordion.Item id="mcp">
            <Accordion.Heading><Accordion.Trigger><span className={styles.accordionTitle}><ServerCog size={17} /> MCP servers <b>{mcpServers.length}</b></span><Accordion.Indicator><ChevronDown size={16} /></Accordion.Indicator></Accordion.Trigger></Accordion.Heading>
            <Accordion.Panel><Accordion.Body>
              {mcpServers.length ? <div className={styles.serverList}>{mcpServers.map((server) => (
                <div key={server.name} className={styles.serverRow}><span className={styles.serverMark} /><span><strong>{server.name}</strong><code>{[server.command, ...server.args].filter(Boolean).join(" ")}</code></span><Chip size="sm" variant="tertiary"><Chip.Label>{server.transport ?? "—"}</Chip.Label></Chip></div>
              ))}</div> : <p className={styles.mutedCopy}>This task declares no MCP servers.</p>}
            </Accordion.Body></Accordion.Panel>
          </Accordion.Item>
          <Accordion.Item id="toml">
            <Accordion.Heading><Accordion.Trigger><span className={styles.accordionTitle}><FileCode2 size={17} /> task.toml</span><Accordion.Indicator><ChevronDown size={16} /></Accordion.Indicator></Accordion.Trigger></Accordion.Heading>
            {/* The same panel as the workbench, read-only; editing is offered there. */}
            <Accordion.Panel><Accordion.Body><TaskTomlPanel taskToml={task.taskToml} config={task.config} verifierModes={task.verifierModes} devUserId={devUserId} /></Accordion.Body></Accordion.Panel>
          </Accordion.Item>
        </Accordion>

        <Surface className={styles.bundleStrip} variant="tertiary"><Archive size={17} /><div><small>Archive object</small><strong>{task.archiveDigest ? "Stored and addressable" : "Index only"}</strong></div>{task.bundleUrl ? <a href={task.bundleUrl} aria-label="Download task bundle"><Download size={16} /></a> : null}</Surface>
      </aside>
    </div>
  );
}

function Fact({ label, value }: { label: string; value: string }) { return <div><dt>{label}</dt><dd>{value}</dd></div>; }

function SectionIntro({ number, eyebrow, title, description }: { number: string; eyebrow: string; title: string; description: string }) {
  return <div className={styles.sectionIntro}><span className={styles.sectionNumber}>{number}</span><div><small>{eyebrow}</small><h2>{title}</h2><p>{description}</p></div></div>;
}

function FilesWorkspace({ task, manifest, devUserId, initialFile }: Pick<TaskInspectorViewProps, "task" | "manifest" | "devUserId" | "initialFile">) {
  const [query, setQuery] = useState("");
  const [selectedPath, setSelectedPath] = useState<string | null>(initialFile ?? null);
  const normalized = query.trim().toLowerCase();
  const matches = normalized && manifest.data ? manifest.data.filter((entry) => entry.path.toLowerCase().includes(normalized)) : [];
  const files = manifest.data?.filter((entry) => !entry.directory) ?? [];
  const bytes = files.reduce((sum, entry) => sum + (entry.sizeBytes ?? 0), 0);
  const selectedEntry = files.find((entry) => entry.path === selectedPath) ?? null;
  const preview = useTaskFile(task.id, selectedPath, devUserId);
  const selectFile = (entry: ManifestEntry) => setSelectedPath(entry.path);
  return (
    <div className={styles.workspace}>
      <div className={styles.workspaceHead}><SectionIntro number="02" eyebrow="Bundle anatomy" title="Explore every artifact" description="Manifest-backed browsing without downloading the archive." /><div className={styles.fileStats}><Metric label="Files" value={String(files.length)} /><Metric label="Total size" value={formatBytes(bytes)} /><Metric label="Directories" value={String((manifest.data?.length ?? 0) - files.length)} /></div></div>
      <Card className={styles.explorer} variant="secondary">
        <Card.Header className={styles.explorerToolbar}><div className={styles.searchBox}><Search size={16} /><input aria-label="Search bundle files" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Search paths, extensions, or directories…" /></div><Chip color="accent" variant="soft" size="sm"><Chip.Label>manifest verified</Chip.Label></Chip></Card.Header>
        <Card.Content className={styles.explorerBody}>{manifest.isPending ? <ExplorerLoading /> : manifest.data ? <div className={styles.fileBrowser}><div className={styles.fileIndex}>{normalized ? <SearchResults entries={matches} query={query} selectedPath={selectedPath} onSelectFile={selectFile} /> : <FileTree entries={manifest.data} selectedPath={selectedPath} onSelectFile={selectFile} compact />}</div><FilePreview entry={selectedEntry} preview={preview} bundleUrl={task.bundleUrl} /></div> : <UnavailablePanel endpoint={`GET /tasks/${task.id}/tree`}>The bundle manifest endpoint is unavailable. File paths, sizes, modes, and digests would appear here without downloading the archive.</UnavailablePanel>}</Card.Content>
      </Card>
    </div>
  );
}

function SearchResults({ entries, query, selectedPath, onSelectFile }: { entries: readonly ManifestEntry[]; query: string; selectedPath: string | null; onSelectFile: (entry: ManifestEntry) => void }) {
  if (!entries.length) return <EmptyCopy icon={<Search />} title={`No files match “${query}”`} body="Try a shorter filename, extension, or directory name." />;
  return <table className={styles.nativeTable}><thead><tr><th>File</th><th>Size</th></tr></thead><tbody>{entries.map((entry) => <tr key={entry.path}><td>{entry.directory ? <><span className={styles.folderGlyph}>◆</span><code>{entry.path}/</code></> : <button type="button" aria-current={selectedPath === entry.path ? "true" : undefined} onClick={() => onSelectFile(entry)} className={styles.searchFileButton}><span className={styles.fileGlyph}>◇</span><code>{entry.path}</code></button>}</td><td>{entry.sizeBytes === null ? "—" : formatBytes(entry.sizeBytes)}</td></tr>)}</tbody></table>;
}

function FilePreview({ entry, preview, bundleUrl }: { entry: ManifestEntry | null; preview: ReturnType<typeof useTaskFile>; bundleUrl: string | null }) {
  if (!entry) return <div className={styles.previewEmpty}><FileCode2 size={28} /><strong>Select a file to preview</strong><span>Text content is fetched from its verified GCS object only when you open it.</span></div>;
  return <section className={styles.previewPane} aria-label={`Preview ${entry.path}`}>
    <header className={styles.previewHeader}><div><FileCode2 size={15} /><span><strong>{entry.path}</strong><small>{fileKind(entry.path)} · {entry.mode ?? "—"} · {entry.sizeBytes === null ? "—" : formatBytes(entry.sizeBytes)}</small></span></div>{bundleUrl ? <a href={bundleUrl}><Download size={14} /> Bundle</a> : null}</header>
    <div className={styles.previewDigest} title={entry.digest ?? undefined}>{entry.digest ?? "No content digest"}</div>
    {preview.isPending ? <ExplorerLoading /> : preview.error ? <div className={styles.previewError} role="alert"><XCircle size={18} /><div><strong>Preview unavailable</strong><span>{preview.error.message}</span></div></div> : preview.data ? <pre className={styles.fileContent}><code>{preview.data.content}</code></pre> : null}
  </section>;
}

function fileKind(path: string): string {
  const name = path.slice(path.lastIndexOf("/") + 1);
  const extension = name.includes(".") ? name.slice(name.lastIndexOf(".") + 1) : "text";
  return extension.toUpperCase();
}

function ExplorerLoading() { return <div className={styles.loadingRows}>{[0, 1, 2, 3, 4].map((row) => <span key={row} style={{ width: `${88 - row * 7}%` }} />)}</div>; }

/** Show validity checks and criteria with weights only where their scoring policy permits. */
function EvaluationWorkspace({ task }: { task: TaskInspection }) {
  const gate = task.gate;
  const showWeights = task.criteria.criteria.some((criterion) => criterionShowsWeight(criterion, task.criteria.aggregation));
  return (
    <div className={styles.workspace}>
      <div className={styles.workspaceHead}><SectionIntro number="03" eyebrow="Quality control" title="Evaluation architecture" description="Validity signals and success criteria in one decision surface." /><Chip color="accent" variant="soft"><Chip.Label>{aggregationLabel(task.criteria.aggregation).replaceAll("_", " ")}</Chip.Label></Chip></div>
      <div className={styles.evaluationGrid}>
        <Card className={styles.gateCard} variant="secondary"><Card.Content><div className={styles.gateHero}><span className={styles.gateIconIdle}>{gate ? <ShieldCheck /> : <Gauge />}</span><div><small>VALIDITY EVIDENCE</small><h2>{gate ? "Recorded per check" : "Awaiting first check"}</h2><p>{gate ? "Each result belongs to this exact task revision." : "No verifier run is attached to this task version yet."}</p></div></div><div className={styles.gateFacts}>{gate?.checks.map((check) => <GateFact key={check.id} check={check} task={task} />)}</div></Card.Content></Card>
        <QualityReport check={gate?.checks.find((check) => check.id === "check")} />
      </div>
      <section className={styles.criteriaSection}>
        <div className={styles.criteriaHeading}><div><small>{showWeights ? "WEIGHTED RUBRIC" : "VERIFIER RUBRIC"}</small><h3>{task.criteria.criteria.length} success criteria</h3></div>{showWeights ? <span>Weight</span> : null}</div>
        {task.criteria.criteria.length ? task.criteria.criteria.map((criterion, index) => <div key={criterionKey(criterion)} className={styles.criterionRow} style={{ "--delay": `${index * 35}ms` } as React.CSSProperties}><span className={styles.criterionIndex}>{String(index + 1).padStart(2, "0")}</span><div className={styles.criterionCopy}><div><Chip color={criterion.kind === "judge" ? "accent" : "default"} size="sm"><Chip.Label>{criterion.kind}</Chip.Label></Chip>{criterion.dimension ? <span>{criterion.dimension}</span> : null}</div><p>{criterion.statement}</p></div>{criterionShowsWeight(criterion, task.criteria.aggregation) ? <div className={styles.weight}><strong>{criterion.weight}</strong><span><i style={{ width: `${Math.min(100, criterion.weight * 28)}%` }} /></span></div> : null}</div>) : <EmptyCopy icon={<ShieldCheck />} title="No projected criteria" body="This task version does not expose structured criteria." />}
      </section>
    </div>
  );
}

function GateFact({ check, task }: { check: GateCheck; task: TaskInspection }) {
  const name = gateFactName(check);
  const detail = gateFactDetail(check, task);
  const status =
    check.kind === "info"
      ? task.gate?.canaryPresent
        ? "Present"
        : "Absent"
      : statusLabel(check.status);
  return (
    <div
      className={styles.gateFact}
      data-kind={check.kind}
      data-status={check.status}
    >
      <small>{name}</small>
      <strong>{status}</strong>
      {detail ? <span>{detail}</span> : null}
      {check.executionLane ? (
        <span className={styles.executionLane}>{check.executionLane}</span>
      ) : null}
      {check.status === "running" && check.jobId ? (
        <Link
          href={`/tasks/${task.id}`}
          aria-label={`Open active ${name} job`}
        >
          Open job <ArrowUpRight size={12} />
        </Link>
      ) : null}
    </div>
  );
}

function QualityReport({ check }: { check: GateCheck | undefined }) {
  if (!check?.report || !check.trialId) {
    return (
      <Surface className={styles.qualityRail} variant="tertiary">
        <ShieldCheck size={18} />
        <div>
          <small>HARBOR ANALYZE</small>
          <strong>{check ? statusLabel(check.status) : "Not recorded"}</strong>
          <span>No retained analysis report</span>
        </div>
      </Surface>
    );
  }
  return (
    <Surface className={styles.qualityReport} variant="tertiary">
      <div className={styles.reportHead}>
        <ShieldCheck size={18} />
        <div>
          <small>HARBOR ANALYZE</small>
          <strong>{check.report.agent} · {displayModelName(check.report.model)}</strong>
        </div>
      </div>
      <div className={styles.reportCriteria}>
        {check.report.criteria.map((criterion) => (
          <div key={criterion.id}>
            <span
              className={criterionOutcomeClass(criterion.outcome)}
              data-outcome={criterion.outcome}
            >
              {criterion.outcome.replaceAll("_", " ")}
            </span>
            <div>
              <strong>{criterion.id.replaceAll("_", " ")}</strong>
              {criterion.explanation ? <p>{criterion.explanation}</p> : null}
            </div>
          </div>
        ))}
      </div>
      <Link href={`/trials/${check.trialId}`}>
        Open retained analysis <ArrowUpRight size={14} />
      </Link>
    </Surface>
  );
}

function gateFactName(check: GateCheck) {
  if (check.id === "nop") return "NOP";
  if (check.id === "check") return "Analyze";
  return check.id[0].toUpperCase() + check.id.slice(1);
}

function gateFactDetail(check: GateCheck, task: TaskInspection) {
  if (check.status === "void" && check.detail) return check.detail;
  if (check.id === "nop") return rewardDetail(task.gate?.nopReward, 0);
  if (check.id === "oracle") return rewardDetail(task.gate?.oracleReward, 1);
  if (check.kind === "info") return check.detail ?? "Informational provenance";
  return check.detail;
}

function criterionOutcomeClass(outcome: QualityCheckCriterion["outcome"]) {
  if (outcome === "pass") return styles.criterionPass;
  if (outcome === "fail") return styles.criterionFail;
  return styles.criterionNotApplicable;
}

function rewardDetail(reward: number | null | undefined, target: number) {
  return reward === null || reward === undefined
    ? `Target ${target.toFixed(1)}`
    : `Reward ${reward} · target ${target.toFixed(1)}`;
}

function statusLabel(status: GateCheck["status"]) {
  if (status === "not_run") return "Not started";
  if (status === "pass") return "Passed";
  if (status === "fail") return "Failed";
  return status[0].toUpperCase() + status.slice(1);
}

function Metric({ label, value }: { label: string; value: string }) { return <div className={styles.metric}><small>{label}</small><strong>{value}</strong></div>; }

function RunsWorkspace({
  runs,
  devUserId,
}: Pick<TaskInspectorViewProps, "runs" | "devUserId">) {
  if (runs.error) return <div className={styles.workspace}><EmptyCopy icon={<XCircle />} title="Runs unavailable" body={runs.error.message} /></div>;
  if (!runs.data) return <div className={styles.workspace}><ExplorerLoading /></div>;
  const totalCost = retainedRunCostsLabel(runs.data.items);
  const durations = runs.data.items.filter((run) => run.durationMs !== null).map((run) => run.durationMs as number);
  const meanDuration = durations.length ? durations.reduce((sum, value) => sum + value, 0) / durations.length : null;
  return <div className={styles.workspace}><div className={styles.workspaceHead}><SectionIntro number="04" eyebrow="Observed execution" title="Compare every visible run" description="Agent, model, outcome, latency, and cost aligned for rapid trace selection." /><div className={styles.fileStats}><Metric label="Visible runs" value={String(runs.data.items.length)} /><Metric label="Mean duration" value={meanDuration === null ? "—" : formatDuration(meanDuration)} /><Metric label="Known cost" value={totalCost} /></div></div><Spread runs={runs.data.items} />{runs.data.items.length ? <RunsTable runs={runs.data} devUserId={devUserId} /> : <EmptyCopy icon={<Activity />} title="No visible runs" body="Your runs—and everyone’s runs for a public task—will appear here when available." action={<Link href="/runs">Browse all runs <ArrowUpRight size={14} /></Link>} />}</div>;
}

function RunsTable({ runs, devUserId }: { runs: TaskRuns; devUserId: string }) {
  return <><Card className={styles.runTableCard} variant="secondary"><Card.Content><table className={`${styles.nativeTable} ${styles.runTable}`}><thead><tr><th>Outcome</th><th>Agent configuration</th><th>Trace state</th><th>Duration</th><th>Cost</th><th /></tr></thead><tbody>{runs.items.map((run) => <tr key={run.trialId}><td><span className={rewardClass(run.reward)}>{run.reward === null ? "—" : run.reward.toFixed(2)}</span></td><td><strong>{run.agent}</strong><code>{displayModelName(run.model) ?? "no model"}{run.stepCount !== null ? ` · ${run.stepCount} steps` : ""}{run.toolCallCount !== null ? ` · ${run.toolCallCount} calls` : ""}</code></td><td><div className={styles.traceChips}>{run.exceptionType ? <Chip color="warning" size="sm"><Chip.Label>{run.exceptionType}</Chip.Label></Chip> : null}<Chip variant="tertiary" size="sm"><Chip.Label>{run.source === "corpus" ? "trajectory" : "metadata only"}</Chip.Label></Chip></div></td><td><Clock3 size={13} /> {run.durationMs === null ? "—" : formatDuration(run.durationMs)}</td><td><CircleDollarSign size={13} /> {retainedCostLabel(run.costUsd, run.retainedMetrics, "—")}</td><td><RunActions run={run} devUserId={devUserId} /></td></tr>)}</tbody></table></Card.Content></Card><div id="harbor-task-analysis-panel" /></>;
}

function RunActions({ run, devUserId }: { run: TaskRun; devUserId: string }) {
  return (
    <div className={styles.runActions}>
      {run.canAnalyze ? (
        <TrialAnalysisControl
          panelTargetId="harbor-task-analysis-panel"
          trialId={run.trialId}
          devUserId={devUserId}
          agent={run.agent}
          model={run.model}
          title={
            run.model
              ? `Requires a configured credential compatible with ${run.agent} and ${displayModelName(run.model)}`
              : undefined
          }
        />
      ) : null}
      <Link href={run.href} aria-label={`Open ${run.agent} run`}>
        <ArrowUpRight size={16} />
      </Link>
    </div>
  );
}

function Spread({ runs }: { runs: readonly TaskRun[] }) {
  const scored = runs.filter((run) => run.reward !== null);
  if (scored.length < 2) return null;
  const passed = scored.filter((run) => (run.reward as number) >= 1).length;
  const partial = scored.filter((run) => (run.reward as number) > 0 && (run.reward as number) < 1).length;
  const label = passed === scored.length ? "All agents passed" : passed === 0 && partial === 0 ? "All agents failed" : "Agents split";
  return <Surface className={styles.spread} variant="tertiary"><Sparkles size={15} /><strong>{label}</strong><span>{scored.length} scored executions</span></Surface>;
}

function rewardClass(reward: number | null): string {
  if (reward === null) return styles.rewardVoid;
  if (reward >= 1) return styles.rewardOk;
  if (reward > 0) return styles.rewardPartial;
  return styles.rewardFail;
}

function EmptyCopy({ icon, title, body, action }: { icon: React.ReactNode; title: string; body: string; action?: React.ReactNode }) {
  return <EmptyState className={styles.empty}><span>{icon}</span><h3>{title}</h3><p>{body}</p>{action ? <div className={styles.emptyAction}>{action}</div> : null}</EmptyState>;
}
