"use client";

import { Accordion, Card, Chip, EmptyState, Surface } from "@heroui/react";
import {
  Activity,
  Archive,
  ArrowUpRight,
  ChevronDown,
  CircleDollarSign,
  Clock3,
  Download,
  FileCode2,
  Gauge,
  Search,
  ServerCog,
  ShieldCheck,
  Sparkles,
  TerminalSquare,
  XCircle,
} from "lucide-react";
import Link from "next/link";
import { type ReactNode, type RefObject, useEffect, useRef, useState } from "react";

import { FileTree } from "@/components/file-tree";
import { TrialAnalysisControl } from "@/components/trial-analysis-control";
import { UnavailablePanel } from "@/components/unavailable-panel";
import type { GateCheck, QualityCheckCriterion, Task } from "@/contracts";
import { fetchTaskBundleUrl, type ManifestEntry, type TaskRun, type TaskRuns } from "@/data/dataset-client";
import { useTaskFile, useTaskManifest, useTaskRuns } from "@/data/hooks";
import { displayModelName } from "@/lib/self-hosted";
import { retainedCostLabel, retainedRunCostsLabel } from "@/lib/retained-metrics";
import { readTaskToml } from "@/lib/task-toml";
import { taskPageHref } from "@/lib/task-links";
import { formatBytes, formatDuration } from "@/lib/utils";

import styles from "./task-sections.module.css";

/** True once *target* comes within 100px of *root*'s viewport, or at once when *now* is set. */
function useSeenOnce(root: RefObject<HTMLElement | null>, target: RefObject<HTMLElement | null>, now: boolean): boolean {
  // Without IntersectionObserver nothing can say when a section is near, so it counts as seen.
  const [seen, setSeen] = useState(() => typeof IntersectionObserver === "undefined");
  useEffect(() => {
    if (now || seen || !target.current) return;
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) setSeen(true);
    }, { root: root.current, rootMargin: "0px 0px 100px 0px" });
    observer.observe(target.current);
    return () => observer.disconnect();
  }, [now, root, seen, target]);
  return now || seen;
}

/** One labelled section of the task page; a lazy one mounts its body only once scrolled near. */
export function TaskPageSection({ id, label, root, lazy = false, focused = false, children }: {
  id: string;
  label: string;
  /** The scrolling pane the section sits in. */
  root: RefObject<HTMLElement | null>;
  lazy?: boolean;
  /** Named by `?view=`: scrolled into view and mounted at once. */
  focused?: boolean;
  children: ReactNode;
}) {
  const ref = useRef<HTMLElement>(null);
  const near = useSeenOnce(root, ref, !lazy || focused);
  useEffect(() => {
    if (focused) ref.current?.scrollIntoView({ block: "start" });
  }, [focused]);
  return (
    <section ref={ref} id={`task-${id}`} aria-label={label} data-task-section={id} className="border-b border-border-soft">
      {near ? children : <TaskSectionPending />}
    </section>
  );
}

/** The task's runtime profile, MCP servers and bundle download, read from its workspace. */
export function TaskEnvironment({ task }: { task: Task }) {
  const { environment, mcpServers } = readTaskToml(task.taskToml ?? "");
  return (
    <div className={styles.root}>
      <div className={styles.workspace}>
        <aside className={styles.contextRail}>
          <Card className={styles.runtimeCard} variant="secondary">
            <Card.Header className={styles.railHeader}><div><TerminalSquare size={17} /><Card.Title>Runtime profile</Card.Title></div><span className={styles.online}>configured</span></Card.Header>
            <Card.Content><dl className={styles.factList}>
              <Fact label="Container image" value={environment.dockerImage ?? "—"} />
              <Fact label="Network" value={environment.networkMode ?? "—"} />
              <Fact label="Compute" value={`${environment.cpus ?? "—"} CPU · ${environment.memoryMb ?? "—"} MB`} />
              <Fact label="Storage" value={environment.storageMb ? `${environment.storageMb} MB` : "—"} />
              <Fact label="Applications" value={task.apps.length ? `${task.apps.length} connected` : "None"} />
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
          </Accordion>

          <Surface className={styles.bundleStrip} variant="tertiary"><Archive size={17} /><div><small>Archive object</small><strong>{task.archiveDigest ? "Stored and addressable" : "Index only"}</strong></div>{task.archiveDigest ? <BundleDownload taskId={task.id} label="Download task bundle"><Download size={16} /></BundleDownload> : null}</Surface>
        </aside>
      </div>
    </div>
  );
}

/** A download that asks for a fresh presigned bundle URL only when pressed. */
function BundleDownload({ taskId, label, children }: { taskId: string; label: string; children: React.ReactNode }) {
  const [state, setState] = useState<"idle" | "loading" | "absent" | "failed">("idle");
  const download = async () => {
    setState("loading");
    try {
      const url = await fetchTaskBundleUrl(taskId);
      if (!url) return setState("absent");
      window.open(url, "_blank", "noopener,noreferrer");
      setState("idle");
    } catch {
      setState("failed");
    }
  };
  const title = state === "absent" ? "The bundle is not stored" : state === "failed" ? "The bundle link could not be read" : undefined;
  return (
    <button type="button" aria-label={label} title={title} disabled={state === "loading"} onClick={() => void download()}>
      {children}
    </button>
  );
}

/** One label and value row of the runtime profile. */
function Fact({ label, value }: { label: string; value: string }) { return <div><dt>{label}</dt><dd>{value}</dd></div>; }

/** A section's numbered eyebrow, title and one-line description. */
function SectionIntro({ number, eyebrow, title, description }: { number: string; eyebrow: string; title: string; description: string }) {
  return <div className={styles.sectionIntro}><span className={styles.sectionNumber}>{number}</span><div><small>{eyebrow}</small><h2>{title}</h2><p>{description}</p></div></div>;
}

/** The bundle's manifest tree with an on-demand preview of one text file. */
export function TaskFiles({ task, devUserId, initialFile }: { task: Task; devUserId: string; initialFile?: string }) {
  const manifest = useTaskManifest(task.id, devUserId);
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
    <div className={styles.root}>
      <div className={styles.workspace}>
        <div className={styles.workspaceHead}><SectionIntro number="02" eyebrow="Bundle anatomy" title="Explore every artifact" description="Manifest-backed browsing without downloading the archive." /><div className={styles.fileStats}><Metric label="Files" value={String(files.length)} /><Metric label="Total size" value={formatBytes(bytes)} /><Metric label="Directories" value={String((manifest.data?.length ?? 0) - files.length)} /></div></div>
        <Card className={styles.explorer} variant="secondary">
          <Card.Header className={styles.explorerToolbar}><div className={styles.searchBox}><Search size={16} /><input aria-label="Search bundle files" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Search paths, extensions, or directories…" /></div><Chip color="accent" variant="soft" size="sm"><Chip.Label>manifest verified</Chip.Label></Chip></Card.Header>
          <Card.Content className={styles.explorerBody}>{manifest.isPending ? <ExplorerLoading /> : manifest.data ? <div className={styles.fileBrowser}><div className={styles.fileIndex}>{normalized ? <SearchResults entries={matches} query={query} selectedPath={selectedPath} onSelectFile={selectFile} /> : <FileTree entries={manifest.data} selectedPath={selectedPath} onSelectFile={selectFile} compact />}</div><FilePreview entry={selectedEntry} preview={preview} taskId={task.id} archived={Boolean(task.archiveDigest)} /></div> : <UnavailablePanel endpoint={`GET /tasks/${task.id}/tree`}>The bundle manifest endpoint is unavailable. File paths, sizes, modes, and digests would appear here without downloading the archive.</UnavailablePanel>}</Card.Content>
        </Card>
      </div>
    </div>
  );
}

/** Manifest entries whose path matches the search, as a selectable table. */
function SearchResults({ entries, query, selectedPath, onSelectFile }: { entries: readonly ManifestEntry[]; query: string; selectedPath: string | null; onSelectFile: (entry: ManifestEntry) => void }) {
  if (!entries.length) return <EmptyCopy icon={<Search />} title={`No files match “${query}”`} body="Try a shorter filename, extension, or directory name." />;
  return <table className={styles.nativeTable}><thead><tr><th>File</th><th>Size</th></tr></thead><tbody>{entries.map((entry) => <tr key={entry.path}><td>{entry.directory ? <><span className={styles.folderGlyph}>◆</span><code>{entry.path}/</code></> : <button type="button" aria-current={selectedPath === entry.path ? "true" : undefined} onClick={() => onSelectFile(entry)} className={styles.searchFileButton}><span className={styles.fileGlyph}>◇</span><code>{entry.path}</code></button>}</td><td>{entry.sizeBytes === null ? "—" : formatBytes(entry.sizeBytes)}</td></tr>)}</tbody></table>;
}

/** The selected file's header, digest and text, or why it cannot be shown. */
function FilePreview({ entry, preview, taskId, archived }: { entry: ManifestEntry | null; preview: ReturnType<typeof useTaskFile>; taskId: string; archived: boolean }) {
  if (!entry) return <div className={styles.previewEmpty}><FileCode2 size={28} /><strong>Select a file to preview</strong><span>Text content is fetched from its verified GCS object only when you open it.</span></div>;
  return <section className={styles.previewPane} aria-label={`Preview ${entry.path}`}>
    <header className={styles.previewHeader}><div><FileCode2 size={15} /><span><strong>{entry.path}</strong><small>{fileKind(entry.path)} · {entry.mode ?? "—"} · {entry.sizeBytes === null ? "—" : formatBytes(entry.sizeBytes)}</small></span></div>{archived ? <BundleDownload taskId={taskId} label="Download the bundle"><Download size={14} /> Bundle</BundleDownload> : null}</header>
    <div className={styles.previewDigest} title={entry.digest ?? undefined}>{entry.digest ?? "No content digest"}</div>
    {preview.isPending ? <ExplorerLoading /> : preview.error ? <div className={styles.previewError} role="alert"><XCircle size={18} /><div><strong>Preview unavailable</strong><span>{preview.error.message}</span></div></div> : preview.data ? <pre className={styles.fileContent}><code>{preview.data.content}</code></pre> : null}
  </section>;
}

/** The file's extension in capitals, or TEXT when it has none. */
function fileKind(path: string): string {
  const name = path.slice(path.lastIndexOf("/") + 1);
  const extension = name.includes(".") ? name.slice(name.lastIndexOf(".") + 1) : "text";
  return extension.toUpperCase();
}

/** Placeholder rows shown while a read is in flight. */
function ExplorerLoading() { return <div className={styles.loadingRows}>{[0, 1, 2, 3, 4].map((row) => <span key={row} style={{ width: `${88 - row * 7}%` }} />)}</div>; }

/** The skeleton a lazy section shows until it is scrolled near. */
export function TaskSectionPending() {
  return <div className={styles.root}><div className={styles.workspace}><ExplorerLoading /></div></div>;
}

/** The gate rungs' recorded facts and the Harbor Analyze report, from the task's workspace. */
export function TaskGateEvidence({ task }: { task: Task }) {
  const recorded = task.gateEvidence != null;
  const checks = recorded ? task.gate : [];
  return (
    <div className={styles.root}>
      <div className={styles.workspace}>
        <div className={styles.workspaceHead}><SectionIntro number="04" eyebrow="Quality control" title="Validity gate" description="The no-op and oracle rungs and the Harbor Analyze quality report." /></div>
        <div className={styles.evaluationGrid}>
          <Card className={styles.gateCard} variant="secondary"><Card.Content><div className={styles.gateHero}><span className={styles.gateIconIdle}>{recorded ? <ShieldCheck /> : <Gauge />}</span><div><small>VALIDITY EVIDENCE</small><h2>{recorded ? "Recorded per check" : "Awaiting first check"}</h2><p>{recorded ? "Each result belongs to this exact task revision." : "No verifier run is attached to this task version yet."}</p></div></div><div className={styles.gateFacts}>{checks.map((check) => <GateFact key={check.id} check={check} task={task} />)}</div></Card.Content></Card>
          <QualityReport check={checks.find((check) => check.id === "check")} />
        </div>
      </div>
    </div>
  );
}

/** One gate rung's name, status, reward detail, lane and active-job link. */
function GateFact({ check, task }: { check: GateCheck; task: Task }) {
  const name = gateFactName(check);
  const detail = gateFactDetail(check, task);
  const status =
    check.kind === "info"
      ? task.gateEvidence?.canaryPresent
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
          href={taskPageHref(task.id, { job: check.jobId })}
          aria-label={`Open active ${name} job`}
        >
          Open job <ArrowUpRight size={12} />
        </Link>
      ) : null}
    </div>
  );
}

/** The Harbor Analyze rung's retained report, or its status when none was kept. */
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

/** The rung's display name. */
function gateFactName(check: GateCheck) {
  if (check.id === "nop") return "NOP";
  if (check.id === "check") return "Analyze";
  return check.id[0].toUpperCase() + check.id.slice(1);
}

/** The detail under a rung: its void reason, recorded reward or info note. */
function gateFactDetail(check: GateCheck, task: Task) {
  if (check.status === "void" && check.detail) return check.detail;
  if (check.id === "nop") return rewardDetail(task.gateEvidence?.nopReward, 0);
  if (check.id === "oracle") return rewardDetail(task.gateEvidence?.oracleReward, 1);
  if (check.kind === "info") return check.detail ?? "Informational provenance";
  return check.detail;
}

/** The style class for a report criterion's outcome. */
function criterionOutcomeClass(outcome: QualityCheckCriterion["outcome"]) {
  if (outcome === "pass") return styles.criterionPass;
  if (outcome === "fail") return styles.criterionFail;
  return styles.criterionNotApplicable;
}

/** A rung's recorded reward against its target, or the target alone when unrecorded. */
function rewardDetail(reward: number | null | undefined, target: number) {
  return reward === null || reward === undefined
    ? `Target ${target.toFixed(1)}`
    : `Reward ${reward} · target ${target.toFixed(1)}`;
}

/** A gate status as words. */
function statusLabel(status: GateCheck["status"]) {
  if (status === "not_run") return "Not started";
  if (status === "pass") return "Passed";
  if (status === "fail") return "Failed";
  return status[0].toUpperCase() + status.slice(1);
}

/** One labelled figure in a section header. */
function Metric({ label, value }: { label: string; value: string }) { return <div className={styles.metric}><small>{label}</small><strong>{value}</strong></div>; }

/** Every run of this task the viewer may read, with outcome, cost and trace links. */
export function TaskRunsSection({ task, devUserId }: { task: Task; devUserId: string }) {
  const runs = useTaskRuns(task.id, task.digest, devUserId, true);
  return <div className={styles.root}><RunsWorkspace runs={runs} devUserId={devUserId} /></div>;
}

/** The visible runs' summary figures, spread and table, or why they are unavailable. */
function RunsWorkspace({
  runs,
  devUserId,
}: {
  runs: ReturnType<typeof useTaskRuns>;
  devUserId: string;
}) {
  if (runs.error) return <div className={styles.workspace}><EmptyCopy icon={<XCircle />} title="Runs unavailable" body={runs.error.message} /></div>;
  if (!runs.data) return <div className={styles.workspace}><ExplorerLoading /></div>;
  const totalCost = retainedRunCostsLabel(runs.data.items);
  const durations = runs.data.items.filter((run) => run.durationMs !== null).map((run) => run.durationMs as number);
  const meanDuration = durations.length ? durations.reduce((sum, value) => sum + value, 0) / durations.length : null;
  return <div className={styles.workspace}><div className={styles.workspaceHead}><SectionIntro number="03" eyebrow="Observed execution" title="Compare every visible run" description="Agent, model, outcome, latency, and cost aligned for rapid trace selection." /><div className={styles.fileStats}><Metric label="Visible runs" value={String(runs.data.items.length)} /><Metric label="Mean duration" value={meanDuration === null ? "—" : formatDuration(meanDuration)} /><Metric label="Known cost" value={totalCost} /></div></div><Spread runs={runs.data.items} />{runs.data.items.length ? <RunsTable runs={runs.data} devUserId={devUserId} /> : <EmptyCopy icon={<Activity />} title="No visible runs" body="Your runs—and everyone’s runs for a public task—will appear here when available." action={<Link href="/runs">Browse all runs <ArrowUpRight size={14} /></Link>} />}</div>;
}

/** One row per visible run with its outcome, configuration, cost and actions. */
function RunsTable({ runs, devUserId }: { runs: TaskRuns; devUserId: string }) {
  return <><Card className={styles.runTableCard} variant="secondary"><Card.Content><table className={`${styles.nativeTable} ${styles.runTable}`}><thead><tr><th>Outcome</th><th>Agent configuration</th><th>Trace state</th><th>Duration</th><th>Cost</th><th /></tr></thead><tbody>{runs.items.map((run) => <tr key={run.trialId}><td><span className={rewardClass(run.reward)}>{run.reward === null ? "—" : run.reward.toFixed(2)}</span></td><td><strong>{run.agent}</strong><code>{displayModelName(run.model) ?? "no model"}{run.stepCount !== null ? ` · ${run.stepCount} steps` : ""}{run.toolCallCount !== null ? ` · ${run.toolCallCount} calls` : ""}</code></td><td><div className={styles.traceChips}>{run.exceptionType ? <Chip color="warning" size="sm"><Chip.Label>{run.exceptionType}</Chip.Label></Chip> : null}<Chip variant="tertiary" size="sm"><Chip.Label>{run.source === "corpus" ? "trajectory" : "metadata only"}</Chip.Label></Chip></div></td><td><Clock3 size={13} /> {run.durationMs === null ? "—" : formatDuration(run.durationMs)}</td><td><CircleDollarSign size={13} /> {retainedCostLabel(run.costUsd, run.retainedMetrics, "—")}</td><td><RunActions run={run} devUserId={devUserId} /></td></tr>)}</tbody></table></Card.Content></Card><div id="harbor-task-analysis-panel" /></>;
}

/** A run's Harbor Analyze control, when offered, and its trace link. */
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

/** How the scored runs split between pass, partial and fail, once there are two. */
function Spread({ runs }: { runs: readonly TaskRun[] }) {
  const scored = runs.filter((run) => run.reward !== null);
  if (scored.length < 2) return null;
  const passed = scored.filter((run) => (run.reward as number) >= 1).length;
  const partial = scored.filter((run) => (run.reward as number) > 0 && (run.reward as number) < 1).length;
  const label = passed === scored.length ? "All agents passed" : passed === 0 && partial === 0 ? "All agents failed" : "Agents split";
  return <Surface className={styles.spread} variant="tertiary"><Sparkles size={15} /><strong>{label}</strong><span>{scored.length} scored executions</span></Surface>;
}

/** The style class for a run's reward. */
function rewardClass(reward: number | null): string {
  if (reward === null) return styles.rewardVoid;
  if (reward >= 1) return styles.rewardOk;
  if (reward > 0) return styles.rewardPartial;
  return styles.rewardFail;
}

/** An empty state with an icon, title, body and optional action. */
function EmptyCopy({ icon, title, body, action }: { icon: React.ReactNode; title: string; body: string; action?: React.ReactNode }) {
  return <EmptyState className={styles.empty}><span>{icon}</span><h3>{title}</h3><p>{body}</p>{action ? <div className={styles.emptyAction}>{action}</div> : null}</EmptyState>;
}
