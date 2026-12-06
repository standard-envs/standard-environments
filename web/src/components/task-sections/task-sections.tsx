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
  ServerCog,
  ShieldCheck,
  XCircle,
} from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useQuery } from "@tanstack/react-query";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { Fragment, type ReactNode, type RefObject, useEffect, useMemo, useRef, useState } from "react";

import { AnalyzeControl } from "@/components/analyze-control";
import { LeaderboardUnrecordedNotice } from "@/components/leaderboard-unrecorded-notice";
import { SourceBrowser } from "@/components/source-browser";
import { TrialAnalysisControl } from "@/components/trial-analysis-control";
import { Button } from "@/components/ui/button";
import { UnavailablePanel } from "@/components/unavailable-panel";
import type { GateCheck, QualityCheckCriterion, Task } from "@/contracts";
import { fetchJob } from "@/data/client";
import { fetchTaskBundleUrl, type TaskRun, type TaskRuns } from "@/data/dataset-client";
import { queryKeys, useTaskFile, useTaskManifest, useTaskRuns } from "@/data/hooks";
import { passes } from "@/data/runs-client";
import { useIdentity } from "@/lib/identity";
import { TERMINAL_JOB_STATUSES } from "@/lib/job-status";
import { mayOpenRuns } from "@/lib/nav";
import { displayModelName } from "@/lib/self-hosted";
import { retainedCostLabel, retainedRunCostsLabel } from "@/lib/retained-metrics";
import { saveBlob } from "@/lib/download";
import { readTaskToml } from "@/lib/task-toml";
import { taskPageHref, type TaskSection } from "@/lib/task-links";
import { formatBytes, formatDuration } from "@/lib/utils";
import { PreferenceOrReward } from "@/components/preference-or-reward";
import { PreferenceVotesRow } from "@/components/preference-votes";
import { preferenceLabel } from "@/lib/human-preference";

import styles from "./task-sections.module.css";

/** True once *target* comes within 100px of *root*'s viewport, or at once when *now* is set. */
function useSeenOnce(root: RefObject<HTMLElement | null>, target: RefObject<HTMLElement | null>, now: boolean): boolean {
  // Without IntersectionObserver nothing can say when a section is near, so it counts as seen;
  // the server never renders one (the workbench shows "loading workspace…"), so no hydration mismatch.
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
  id: TaskSection;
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
    <section ref={ref} id={`task-${id}`} aria-label={label} data-task-section={id} data-docs-target={`tasks-${id}`} tabIndex={-1} className="border-b border-border-soft">
      {near ? children : <TaskSectionPending />}
    </section>
  );
}

/** The task's runtime profile, MCP servers and bundle download, read from its workspace. */
export function TaskEnvironment({ task }: { task: Task }) {
  const { environment, mcpServers } = readTaskToml(task.taskToml ?? "");
  return (
    <div className={styles.root}>
      <SectionHeader label="Environment" />
      <div className={styles.workspace}>
        <aside className={styles.contextRail}>
          <Card className={styles.runtimeCard} variant="secondary">
            <Card.Content><dl className={styles.factList}>
              <Fact label="Container image" value={environment.dockerImage ?? "—"} />
              <Fact label="Network" value={environment.networkMode ?? "—"} />
              <Fact label="Compute" value={`${environment.cpus ?? "—"} CPU · ${environment.memoryMb ?? "—"} MB`} />
              <Fact label="Storage" value={environment.storageMb ? `${environment.storageMb} MB` : "—"} />
              <Fact label="Applications" value={task.apps.length ? task.apps.map((app) => app.name).join(", ") : "None"} />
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

          <Surface className={styles.bundleStrip} variant="tertiary"><Archive size={17} /><div><small>Task bundle</small><strong>{task.archiveDigest ? "Stored" : "Not stored"}</strong></div>{task.archiveDigest ? <BundleDownload taskId={task.id} label="Download task bundle"><Download size={16} /></BundleDownload> : null}</Surface>
        </aside>
      </div>
    </div>
  );
}

/** A download that asks for a fresh presigned bundle URL only when pressed. */
function BundleDownload({ taskId, label, children }: { taskId: string; label: string; children: React.ReactNode }) {
  const [state, setState] = useState<"idle" | "loading" | "absent" | "failed">("idle");
  /** Read a fresh presigned URL and follow it, or say why there is none. */
  const download = async () => {
    setState("loading");
    try {
      const url = await fetchTaskBundleUrl(taskId);
      if (!url) return setState("absent");
      // A followed link, not window.open: a popup after the await is blocked once the click's activation lapses.
      const link = document.createElement("a");
      link.href = url;
      link.rel = "noopener";
      link.click();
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

/** A section's label and one line of counts, as the instruction and criteria headers show them. */
function SectionHeader({ label, detail }: { label: string; detail?: ReactNode }) {
  return (
    <header className="flex items-center gap-2 px-3 py-2.5">
      <span className="section-label">{label}</span>
      <div className="flex-1" />
      {detail ? <span className="font-mono text-[11px] text-faint">{detail}</span> : null}
    </header>
  );
}

/** The open file's mode and content digest, as the bundle manifest records them. */
function FileFacts({ mode, digest }: { mode: string | null; digest: string | null }) {
  return <>
    <span className="font-mono text-faint">{mode ?? "—"}</span>
    {digest ? <span className="font-mono text-faint" title={digest}>{digest.slice(0, 13)}…</span> : null}
  </>;
}

/** The bundle's files in the harness source browser, previewing one text file on demand. */
export function TaskFiles({ task, devUserId, initialFile }: { task: Task; devUserId: string; initialFile?: string }) {
  const manifest = useTaskManifest(task.id, devUserId);
  const [picked, setPicked] = useState<string | undefined>(initialFile);
  const [copied, setCopied] = useState(false);
  const tree = useMemo(() => {
    const files = manifest.data?.filter((entry) => !entry.directory) ?? [];
    const sizes: Record<string, number> = {};
    for (const entry of files) if (entry.sizeBytes !== null) sizes[entry.path] = entry.sizeBytes;
    return { paths: files.map((entry) => entry.path), sizes };
  }, [manifest.data]);
  const bytes = Object.values(tree.sizes).reduce((sum, size) => sum + size, 0);
  // Like the harness page, open on the instruction when no file was named.
  const path = picked ?? (tree.paths.includes("instruction.md") ? "instruction.md" : tree.paths[0]);
  const preview = useTaskFile(task.id, path ?? null, devUserId);
  const entry = manifest.data?.find((item) => item.path === path);
  const content = preview.data?.content;
  /** Copy the previewed file's text. */
  async function copy(value: string) {
    setCopied(false);
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
    } catch {
      // The text stays selectable in the preview when the clipboard refuses.
    }
  }
  return (
    <div className={styles.root}>
      <SectionHeader label="Files" detail={manifest.data ? `${tree.paths.length} files · ${formatBytes(bytes)}` : undefined} />
      <div className="px-3 pb-3.5">
        {manifest.isPending ? <ExplorerLoading /> : manifest.data ? (
          <SourceBrowser
            tree={tree}
            path={path}
            details={entry ? <FileFacts mode={entry.mode} digest={entry.digest} /> : undefined}
            onSelect={(next) => { setPicked(next); setCopied(false); }}
            content={preview.data?.content}
            loading={Boolean(path) && preview.isPending}
            error={preview.error}
            onDownload={content !== undefined && path ? () => saveBlob(path.slice(path.lastIndexOf("/") + 1), new Blob([content], { type: "text/plain;charset=utf-8" })) : undefined}
            copied={copied}
            onCopy={copy}
          />
        ) : <UnavailablePanel endpoint={`GET /tasks/${task.id}/tree`}>The bundle manifest endpoint is unavailable.</UnavailablePanel>}
      </div>
    </div>
  );
}

/** Placeholder rows shown while a read is in flight. */
function ExplorerLoading() { return <div className={styles.loadingRows}>{[0, 1, 2, 3, 4].map((row) => <span key={row} style={{ width: `${88 - row * 7}%` }} />)}</div>; }

/** The skeleton a lazy section shows until it is scrolled near. */
function TaskSectionPending() {
  return <div className={styles.root}><div className={styles.workspace}><ExplorerLoading /></div></div>;
}

/** The gate rungs' recorded facts and the Harbor Analyze report, from the task's workspace. */
export function TaskGateEvidence({ task }: { task: Task }) {
  const recorded = task.gateEvidence != null;
  const checks = recorded ? task.gate : [];
  return (
    <div className={styles.root}>
      <SectionHeader label="Gate checks" detail={recorded ? undefined : "no check run yet"} />
      <div className={styles.workspace}>
        <div className={styles.evaluationGrid}>
          <Card className={styles.gateCard} variant="secondary"><Card.Content><div className={styles.gateFacts}>{checks.map((check) => <GateFact key={check.id} check={check} task={task} />)}</div></Card.Content></Card>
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
  if (check.id === "check") return "Check";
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

/** The runs of this task across its versions that the viewer may read, with outcome, cost and trace links. */
export function TaskRunsSection({ task, devUserId, scrollRoot }: {
  task: Task;
  devUserId: string;
  scrollRoot?: RefObject<HTMLElement | null>;
}) {
  const runs = useTaskRuns(task, devUserId, true);
  return <div className={styles.root}><RunsWorkspace runs={runs} devUserId={devUserId} scrollRoot={scrollRoot} /></div>;
}

/** The visible runs' header counts and table, or why they are unavailable. */
function RunsWorkspace({ runs, devUserId, scrollRoot }: {
  runs: ReturnType<typeof useTaskRuns>;
  devUserId: string;
  scrollRoot?: RefObject<HTMLElement | null>;
}) {
  const { identity, capabilities } = useIdentity();
  if (runs.error) {
    return (
      <div className={styles.workspace}>
        <EmptyCopy icon={<XCircle />} title="Runs unavailable" body={runs.error.message} action={
          <Button type="button" size="sm" disabled={runs.isFetching} onClick={() => void runs.refetch()}>
            Try again
          </Button>
        } />
      </div>
    );
  }
  if (!runs.data) return <div className={styles.workspace}><ExplorerLoading /></div>;
  const totalCost = retainedRunCostsLabel(runs.data.items);
  const durations = runs.data.items.filter((run) => run.durationMs !== null).map((run) => run.durationMs as number);
  const meanDuration = durations.length ? durations.reduce((sum, value) => sum + value, 0) / durations.length : null;
  const count = runs.data.items.length;
  const detail = count ? `${count} ${count === 1 ? "run" : "runs"} · mean ${meanDuration === null ? "—" : formatDuration(meanDuration)} · ${totalCost}` : undefined;
  return <><SectionHeader label="Runs" detail={detail} /><div className={styles.workspace}>{count ? <RunsTable runs={runs.data} devUserId={devUserId} scrollRoot={scrollRoot} /> : <EmptyCopy icon={<Activity />} title="No visible runs" body="Your runs—and everyone’s runs for a public task—will appear here when available." action={mayOpenRuns(identity, capabilities) ? <Link href="/runs">Browse all runs <ArrowUpRight size={14} /></Link> : undefined} />}</div></>;
}

/** One row per visible run with its outcome, configuration, error, duration, cost and actions. */
function RunsTable({ runs, devUserId, scrollRoot }: {
  runs: TaskRuns;
  devUserId: string;
  scrollRoot?: RefObject<HTMLElement | null>;
}) {
  // Every row's Harbor analysis portals into one panel, so only the last one opened shows.
  const [harborTrial, setHarborTrial] = useState<string | null>(null);
  const [votesShown, setVotesShown] = useState<ReadonlySet<string>>(() => new Set());
  const runRows = useRef<HTMLTableSectionElement>(null);
  const [eagerActions] = useState(() => typeof IntersectionObserver === "undefined");
  const [seenActions, setSeenActions] = useState<ReadonlySet<string>>(() => new Set());
  useEffect(() => {
    const body = runRows.current;
    if (eagerActions || !body) return;
    const observer = new IntersectionObserver((entries) => {
      const near: string[] = [];
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        const id = (entry.target as HTMLTableRowElement).dataset.pendingRunActions;
        if (id) near.push(id);
        observer.unobserve(entry.target);
      }
      if (near.length) setSeenActions((seen) => new Set([...seen, ...near]));
    }, { root: scrollRoot?.current, rootMargin: "100px 0px" });
    for (const row of body.querySelectorAll("tr[data-pending-run-actions]")) observer.observe(row);
    return () => observer.disconnect();
  }, [eagerActions, runs.items, scrollRoot]);

  useEffect(() => {
    /** A direct report link can load its row's analysis while the row is offscreen. */
    function mountLinkedAnalysis(event?: PopStateEvent) {
      const params = new URLSearchParams(window.location.search);
      const trial = params.get("analysisTrial");
      if (!trial || !params.get("analysis") || !runs.items.some((run) => run.canAnalyze && run.trialId === trial)) return;
      if (!eagerActions) setSeenActions((seen) => seen.has(trial) ? seen : new Set([...seen, trial]));
      if (event) setHarborTrial(trial);
    }
    mountLinkedAnalysis();
    window.addEventListener("popstate", mountLinkedAnalysis);
    return () => window.removeEventListener("popstate", mountLinkedAnalysis);
  }, [eagerActions, runs.items]);
  /** Open or close one trial's votes row under its run. */
  const toggleVotes = (trialId: string) => setVotesShown((current) => {
    const next = new Set(current);
    if (next.has(trialId)) next.delete(trialId); else next.add(trialId);
    return next;
  });
  return (
    <>
      <Card className={styles.runTableCard} variant="secondary">
        <Card.Content>
          <table className={`${styles.nativeTable} ${styles.runTable}`}>
            <thead><tr><th>Outcome</th><th>Agent configuration</th><th>Error</th><th>Duration</th><th>Cost</th><th /></tr></thead>
            <tbody ref={runRows}>
              {runs.items.map((run) => {
                const hasAnalysis = Boolean(run.jobId || run.canAnalyze);
                const showActions = eagerActions || seenActions.has(run.trialId);
                const preference = preferenceLabel(run.humanPreference, run.reward);
                const grade = rewardClass(run.reward, run.solved);
                const failed = run.attemptOutcome === "failed";
                const rewardStyle = preference === null ? grade : `${grade} ${styles.rewardText}`;
                const outcomeClass = failed ? styles.rewardFail : rewardStyle;
                const rewardText = run.reward === null ? "—" : run.reward.toFixed(2);
                return (
                  <Fragment key={run.trialId}>
                    <tr data-pending-run-actions={hasAnalysis && !showActions ? run.trialId : undefined}>
                      <td>
                        <span className={outcomeClass}>
                          {failed ? "Failed" : (
                            <PreferenceOrReward preference={run.humanPreference} trialId={run.trialId} reward={run.reward} votes={{ shown: votesShown.has(run.trialId), onToggle: () => toggleVotes(run.trialId) }}>
                              {rewardText}
                            </PreferenceOrReward>
                          )}
                        </span>
                        {run.reward !== null && run.rewardDimension && run.rewardDimension !== "reward" && preference === null ? <small className={styles.rewardDimension}>{run.rewardDimension}</small> : null}
                        <LeaderboardUnrecordedNotice reasons={run.leaderboardUnrecorded ? [run.leaderboardUnrecorded] : []} className="mt-1 max-w-[28ch]" />
                      </td>
                      <td>
                        <strong>{run.agent}{run.taskVersion ? <Chip size="sm" className={styles.runVersion}><Chip.Label>v{run.taskVersion}</Chip.Label></Chip> : null}</strong>
                        <code>{displayModelName(run.model) ?? "no model"}{run.stepCount !== null ? ` · ${run.stepCount} steps` : ""}{run.toolCallCount !== null ? ` · ${run.toolCallCount} calls` : ""}</code>
                      </td>
                      <td><RunError run={run} /></td>
                      <td><Clock3 size={13} /> {run.durationMs === null ? "—" : formatDuration(run.durationMs)}</td>
                      <td><CircleDollarSign size={13} /> {retainedCostLabel(run.costUsd, run.retainedMetrics, "—")}</td>
                      <td>
                        <div className={styles.runActions}>
                          {showActions && hasAnalysis ? <RunAnalysisActions run={run} devUserId={devUserId} harborShown={harborTrial === null ? undefined : harborTrial === run.trialId} onHarborShow={() => setHarborTrial(run.trialId)} /> : null}
                          <Link href={run.href} aria-label={`Open ${run.agent} run`} className={styles.traceLink}><ArrowUpRight size={16} /></Link>
                        </div>
                      </td>
                    </tr>
                    {votesShown.has(run.trialId) ? <PreferenceVotesRow trialId={run.trialId} colSpan={6} /> : null}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </Card.Content>
      </Card>
      <div id="harbor-task-analysis-panel" />
    </>
  );
}

/** Why a run errored: the platform's failure code when it classified one, else the exception; the tooltip has both. */
function RunError({ run }: { run: TaskRun }) {
  const label = run.attemptFailure?.code ?? run.exceptionType;
  if (!label) return null;
  const detail = [run.exceptionType, run.attemptFailure?.message].filter(Boolean).join(": ");
  return <Chip color="warning" size="sm"><Chip.Label title={detail || undefined}>{label}</Chip.Label></Chip>;
}

/** A run's GE and Harbor analyze controls with access to earlier reports. */
function RunAnalysisActions({ run, devUserId, harborShown, onHarborShow }: { run: TaskRun; devUserId: string; harborShown?: boolean; onHarborShow: () => void }) {
  const router = useRouter();
  const { identity, capabilities } = useIdentity();
  const [picked, setPicked] = useState<string>();
  const mayLaunch = run.submittedBy === identity.userId || capabilities.isAdmin;
  // A finished trial can belong to a job still running others; like the trial page, launch only once the job ends.
  const jobKey = queryKeys.job(run.jobId ?? "", devUserId);
  const job = useQuery({
    queryKey: jobKey,
    queryFn: () => fetchJob(run.jobId as string),
    enabled: Boolean(run.jobId) && mayLaunch,
  });
  useLiveSubjects([job.data && !TERMINAL_JOB_STATUSES.has(job.data.status) && liveSubject.job(run.jobId)], jobKey);
  return (
    <>
      {run.jobId ? (
        <AnalyzeControl
          target={{ kind: "jobs", jobIds: [run.jobId] }}
          launchable={mayLaunch && TERMINAL_JOB_STATUSES.has(job.data?.status ?? "")}
          picked={picked}
          onPick={setPicked}
          onView={(analysisId) => router.push(`/benchmarks/analyses/${analysisId}`)}
        />
      ) : null}
      {run.canAnalyze ? (
        <TrialAnalysisControl
          panelTargetId="harbor-task-analysis-panel"
          revealLinkedReport
          trialId={run.trialId}
          devUserId={devUserId}
          agent={run.agent}
          model={run.model}
          title={run.model ? `Requires a configured credential compatible with ${run.agent} and ${displayModelName(run.model)}` : undefined}
          shown={harborShown}
          onShow={onHarborShow}
        />
      ) : null}
    </>
  );
}

/** The style class for a run's reward: passing (`passes`), else partial or failing. */
function rewardClass(reward: number | null, solved: boolean | null | undefined): string {
  if (reward === null) return styles.rewardVoid;
  if (passes(reward, solved)) return styles.rewardOk;
  if (reward > 0) return styles.rewardPartial;
  return styles.rewardFail;
}

/** An empty state with an icon, title, body and optional action. */
function EmptyCopy({ icon, title, body, action }: { icon: React.ReactNode; title: string; body: string; action?: React.ReactNode }) {
  return <EmptyState className={styles.empty}><span>{icon}</span><h3>{title}</h3><p>{body}</p>{action ? <div className={styles.emptyAction}>{action}</div> : null}</EmptyState>;
}
