"use client";

import Link from "next/link";
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { useStudioAliasHandoff } from "@/lib/use-studio-alias-handoff";
import { useStudioModelBindings } from "@/lib/use-studio-model-bindings";
import { useModelSettings } from "@/lib/use-model-settings";
import { ModelSettingsForm } from "@/components/model-settings-form";
import { findStudioLoadModel } from "@/lib/self-hosted";
import { AgentSelector } from "@/components/agent-selector";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { TeamLineup, TeamNames, teamGroupRun, teamLane, useTeamLineup, type LineupTask } from "@/components/team-lineup";
import { collectTeamModelSettings, TeamModelSettingsPanel } from "@/components/team-model-settings";
import {
  JudgeControls,
  LaneReadinessRecheck,
  pickedRowRefusal,
  resolveRunTargetRefusal,
  useDelistedTargetConfirmation,
  useJudgeSetup,
  withRosterCredentials,
} from "@/components/run-setup";
import { Button } from "@/components/ui/button";
import type { EndpointModel, ModelEndpoint, RunTargetSelection } from "@/contracts";
import {
  cardRow,
  harnessVersionsFor,
  harnessVersionRefusalIndex,
  rowKeyOf,
  siblingDuplicateRefusal,
  siblingRunGroups,
} from "@/lib/harness-versions";
import { ApiRequestError, fetchEndpoint, HarnessVersionRequestError, type CredentialModelListing, type ProvisioningModel } from "@/data/client";
import { useAgentCatalog } from "@/data/agent-catalog-hooks";
import { queryKeys, useCorpusTasks, usePickerRoster, useVault, useVersionFallbackRows } from "@/data/hooks";
import {
  credentialListingRefusal,
  rosterWithListings,
  selectorVerdictsWithCatalog,
  studioLoadNoticeText,
  studioLoadNotices,
  samplingPendingRefusal,
  studioLoadRefusal,
  withSamplingPending,
} from "@/lib/harness-routing";
import { useExecutionLanes } from "@/data/run-groups-hooks";
import { OrgSlot, rawTitle } from "@/components/task-label";
import { usePersonNames } from "@/data/person-names-hooks";
import {
  sourceHref,
  sourceKey,
  submitComparison,
  submitRunGroup,
  type BenchmarkSource,
  type ComparisonOrigin,
  type RunGroup,
  type SubmitRunGroupInput,
} from "@/data/run-groups-client";
import {
  configuredRunRequest,
  judgeConfigurationRefusal,
  judgePickFromEnvironment,
  judgeRouteRefusal,
} from "@/data/run-setup";
import type { CampaignSetup } from "@/data/campaigns-client";
import { lockedTarget, seedTarget } from "@/lib/campaign-target";
import { launchDraftSlot, readLaunchDraft, writeLaunchDraft } from "@/lib/launch-draft";
import { cn } from "@/lib/utils";

import { SkillOverlayStep } from "./skill-overlay-step";
import {
  applyStudioEndpointDetail,
  createStudioSave,
  freshStudioEndpoints,
  refreshStudioEndpointSettings,
  verifyLaunchStudioRefreshes,
  type PendingStudioRefresh,
  type ReconcileModelSpec,
  type StudioSave,
  type SupersededStudioRefresh,
} from "./studio-launch-verification";

const MAX_ROUNDS = 8;
const MAX_AUTOMATIC_RETRIES = 8;
const TASK_PAGE_SIZE = 500;
export const MAX_SUBSET_TASKS = 500;
const NO_TASKS: readonly LineupTask[] = [];

type TaskSelectionMode = "all" | "subset";
/** A lane provider from the server registry; the radios render whatever it lists. */
type RunLane = string;

interface PendingLaunch {
  readonly key: string;
  readonly fingerprint: string;
  readonly savedAt: number;
}

/** A reload after a lost response picks the launch up; a later launch is a new one. */
const PENDING_LAUNCH_TTL_MS = 15 * 60 * 1000;

/** One submission of a launch: the ordinary tasks, or teams that share a roster. */
interface LaunchPart {
  /** What its error is told by when the launch has several parts. */
  readonly label: string;
  readonly selection: SubmitRunGroupInput["selection"];
  readonly requests: readonly SubmitRunGroupInput["run"][];
}

/** The part of *cap* that runs *from* to *from + count* of *runs* take, so a launch never passes its own cap. */
function capShare(cap: number, runs: number, from: number, count = 1): number {
  const upTo = (index: number) => index * Math.floor(cap / runs) + Math.min(index, cap % runs);
  return upTo(from + count) - upTo(from);
}

/** SHA-256 of one exact request: the browser keeps this, since the request can hold a value the user typed. */
async function requestDigest(request: string): Promise<string> {
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(request));
  return Array.from(new Uint8Array(bytes), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

/** The launch still waiting on a response for one exact request; storage may be off. */
function readPendingLaunch(slot: string): PendingLaunch | null {
  try {
    const stored: unknown = JSON.parse(window.localStorage.getItem(slot) ?? "null");
    return stored &&
      typeof stored === "object" &&
      typeof (stored as PendingLaunch).key === "string" &&
      typeof (stored as PendingLaunch).fingerprint === "string" &&
      typeof (stored as PendingLaunch).savedAt === "number" &&
      Date.now() - (stored as PendingLaunch).savedAt < PENDING_LAUNCH_TTL_MS
      ? (stored as PendingLaunch)
      : null;
  } catch {
    return null;
  }
}

function writePendingLaunch(slot: string, pending: PendingLaunch | null): void {
  try {
    if (pending) window.localStorage.setItem(slot, JSON.stringify(pending));
    else window.localStorage.removeItem(slot);
  } catch {
    // Without storage a reload cannot pick the launch up; the in-page key still can.
  }
}

/** *target* with the key the user picked, or none: Run's refusal fills the roster's own
 *  in again, and names only a key the user chose (PR 2707 r2). */
function asPicked(target: RunTargetSelection, picked: RunTargetSelection | undefined): RunTargetSelection {
  if (!picked || picked.credentialId || !target.credentialId) return target;
  const next: { -readonly [K in keyof RunTargetSelection]: RunTargetSelection[K] } = { ...target };
  delete next.credentialId;
  if (picked.credentialSource) next.credentialSource = picked.credentialSource;
  else delete next.credentialSource;
  return next;
}

// Review finding shown invalid (PR 2725 r3): this is exported for its unit test of a pure mapping, and
// the launcher-level IkB- test fails when the call site drops `keysChosen`, so the wiring stays covered.
/** The selector's next cards as picked: an untouched card maps back to its pick, a card a switch moved
 *  keeps its key (PR 2707 IkB-), and an edit that kept a card's filled key on its route drops it (r4, r5). */
export function asPickedCards(
  next: readonly RunTargetSelection[],
  shown: readonly RunTargetSelection[],
  picked: readonly RunTargetSelection[],
  keysChosen?: readonly number[],
): RunTargetSelection[] {
  return next.map((target, index) => {
    const at = shown.indexOf(target);
    if (at >= 0) return picked[at] ?? target;
    if (keysChosen?.includes(index)) return target;
    const was = next.length === shown.length ? shown[index] : undefined;
    const keptFill = was && target.credentialId === was.credentialId && target.gateway === was.gateway;
    return keptFill ? asPicked(target, picked[index]) : target;
  });
}

/** The two prompt arms a benchmark's Prompts workspace launches side by side. */
export interface PromptArms {
  readonly qaProposalId?: string;
  /** What the edits came from, so the comparison's verdict lands on it. */
  readonly origin?: ComparisonOrigin;
  /** Overlay of the repository's committed skills: the "Committed prompts" arm; null
   *  when the repository declares no skills. */
  readonly committedOverlayId: string | null;
  /** Overlay carrying the workspace's skill edits: the "Edited prompts" arm. */
  readonly editedOverlayId: string | null;
  /** Member task id -> the draft revision the edited arm runs in its slot. */
  readonly taskDrafts: NonNullable<SubmitRunGroupInput["run"]["taskDrafts"]>;
}

/** Runs the launcher for a campaign's range instead of a plain run group. */
export interface CampaignLaunch {
  /** What a join must match; a start picks its setup here. */
  readonly setup: CampaignSetup | null;
  /** The form's heading and its button. */
  readonly action: string;
  /** What is being launched beyond the run, so a new range never replays an old key. */
  readonly intent: string;
  /** Said beside the launch button. */
  readonly notice?: ReactNode;
  /** Drawn in the launch button's row, such as a start's Run immediately. */
  readonly beside?: ReactNode;
  /** Sends the launch; *key* stays the same for a retry of this exact request. */
  readonly submit: (run: SubmitRunGroupInput["run"], key: string) => Promise<void>;
}

/** Launches a benchmark's tasks, all or `taskSelection`, as one run group, or a campaign's
 * range in pieces; remounts when the source or user changes so a launch never carries over. */
export function BenchmarkRunLauncher({
  source,
  devUserId,
  taskSelection,
  tasks,
  selectedTaskCount,
  totalTaskCount,
  resultKey,
  onLaunchingChange,
  promptArms,
  onLaunched,
  campaign,
}: {
  source: BenchmarkSource;
  devUserId: string;
  taskSelection?: SubmitRunGroupInput["selection"];
  /** The selected versions, so those whose task.toml names a team get its roster. */
  tasks?: readonly LineupTask[];
  selectedTaskCount?: number;
  totalTaskCount?: number;
  /** What a result is shown under, when it is not the submitted selection itself; a
   * launch always submits `taskSelection`. */
  resultKey?: string;
  /** Told while a launch is in flight, so a page that owns the selection holds it. */
  onLaunchingChange?: (launching: boolean) => void;
  /** Launch every version as a Committed prompts and an Edited prompts group. */
  promptArms?: PromptArms;
  /** Told once the server accepted the launch. */
  onLaunched?: (groups: readonly RunGroup[]) => void;
  /** Launch a campaign's range; `taskSelection` then only carries its count. */
  campaign?: CampaignLaunch;
}) {
  return (
    <BenchmarkRunLauncherIntent
      key={JSON.stringify([sourceKey(source), devUserId])}
      source={source}
      devUserId={devUserId}
      taskSelection={taskSelection}
      tasks={tasks}
      selectedTaskCount={selectedTaskCount}
      totalTaskCount={totalTaskCount}
      resultKey={resultKey}
      onLaunchingChange={onLaunchingChange}
      promptArms={promptArms}
      onLaunched={onLaunched}
      campaign={campaign}
    />
  );
}

/** Configure the selected benchmark tasks and submit one retained launch intent. */
function BenchmarkRunLauncherIntent({
  source,
  devUserId,
  taskSelection,
  tasks: selectedTasks = NO_TASKS,
  selectedTaskCount: controlledSelectedCount,
  totalTaskCount: controlledTotalCount,
  resultKey,
  onLaunchingChange,
  promptArms,
  onLaunched,
  campaign,
}: {
  source: BenchmarkSource;
  devUserId: string;
  campaign?: CampaignLaunch;
  onLaunchingChange?: (launching: boolean) => void;
  promptArms?: PromptArms;
  onLaunched?: (groups: readonly RunGroup[]) => void;
  taskSelection?: SubmitRunGroupInput["selection"];
  tasks?: readonly LineupTask[];
  selectedTaskCount?: number;
  totalTaskCount?: number;
  resultKey?: string;
}) {
  const queryClient = useQueryClient();
  const modelSettings = useModelSettings();
  const controlled = taskSelection !== undefined;
  const [taskOffset, setTaskOffset] = useState(0);
  // Only a publication can list its own tasks here; a custom page always passes a selection.
  const tasks = useCorpusTasks(
    devUserId,
    {
      datasetId: source.id,
      limit: TASK_PAGE_SIZE,
      offset: taskOffset,
    },
    !controlled && source.kind === "dataset",
  );
  const rawJudge = useJudgeSetup(devUserId);
  // Shares the query cache with `useJudgeSetup`'s own vault call; this one
  // reads the endpoint list the studio load form and launch gate both need.
  const vault = useVault(devUserId);

  const [selectionMode, setSelectionMode] =
    useState<TaskSelectionMode>("all");
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  // A join's setup, whose fields no pick on this form may move.
  const locked = campaign?.setup ?? null;
  const draftSlot = launchDraftSlot(devUserId, sourceKey(source), promptArms ? "prompts" : campaign ? "campaign" : "tasks");
  // A free launch reopens on this browser tab's last picks; a join keeps the setup it joins.
  // Review finding shown invalid (2026-11-11): every mount follows a client action (a task pick, Run,
  // a chosen benchmark), so the launcher never renders on the server and this read cannot mismatch.
  const [draft] = useState(() => (locked ? null : readLaunchDraft(draftSlot)));
  const keptJudge = draft?.judge.backend ? draft.judge : null;
  // The kept judge stays stored until it is back on the form, so an early write cannot clear it.
  // A join's judge is restored the same way, and a launch is refused until either is back on the form.
  const [judgeRestored, setJudgeRestored] = useState(!locked && keptJudge === null);
  // task.toml says which versions name their own agents; those run its roster, the rest the agent picked here.
  const lineup = useTeamLineup({ user: devUserId, tasks: selectedTasks, judge: rawJudge, kept: draft?.lineup,
    onEdit: () => changeIntent(() => undefined) });
  const { judge } = lineup;
  const teamIds = new Set([...lineup.teams.map(({ task }) => task.id), ...lineup.unread]);
  const hasTeams = teamIds.size > 0 && !promptArms;
  const hasSingles = !hasTeams || selectedTasks.length > teamIds.size;
  const [rawTargets, setTargets] = useState<readonly RunTargetSelection[]>(
    locked ? [seedTarget(locked)] : (draft?.targets ?? []),
  );
  const agents = usePickerRoster(devUserId, rawTargets);
  const catalog = useAgentCatalog(devUserId);
  const selectorAgents = useMemo(
    /** Append unavailable catalog harnesses once the roster settles or keeps cached rows. */
    () =>
      selectorVerdictsWithCatalog(
        {
          isPending: agents.isPending,
          isError: agents.isError,
          verdicts: agents.verdicts,
          unreadable: agents.unreadable,
        },
        catalog.data?.items,
      ),
    [agents.isPending, agents.isError, agents.verdicts, agents.unreadable, catalog.data?.items],
  );
  const versionFallbackRows = useVersionFallbackRows(devUserId, rawTargets, agents.rowErrors);
  const [credentialListings, setCredentialListings] = useState<
    ReadonlyMap<string, CredentialModelListing>
  >(new Map());
  // The picker's live listings ride the roster (424, Codex r6); memoised so
  // the delisted-target lookup sees one roster per refresh (Codex r7).
  const roster = useMemo(
    () => rosterWithListings([...agents.rows.values()], credentialListings),
    [agents.rows, credentialListings],
  );
  const pickerRows = useMemo(
    () => new Map(roster.map((agent) => [rowKeyOf(agent), agent])),
    [roster],
  );
  // 488: a target built before the roster could name its credential reads with
  // the roster's satisfying one, so the selector's listing discovery sees it too.
  const targets = useMemo(() => {
    // Picks for ordinary tasks wait while none is selected.
    if (!hasSingles) return [];
    const resolved = withRosterCredentials(roster, rawTargets);
    return locked
      ? resolved.map((target) => lockedTarget(target, locked, cardRow(roster, target)))
      : resolved;
  }, [hasSingles, roster, rawTargets, locked]);
  // Run reads each key as the user picked it; the fill above attaches one they never chose (PR 2707 r2).
  const chosenTargets = useMemo(
    () => targets.map((target, index) => asPicked(target, rawTargets[index])),
    [targets, rawTargets],
  );
  const [rounds, setRounds] = useState(locked?.nAttempts ?? draft?.rounds ?? 1);
  // `null` until the user edits the cap; a cleared field stays uncapped.
  const [maxConcurrencyInput, setMaxConcurrencyInput] = useState<string | null>(draft?.maxConcurrency ?? null);
  // "" runs each task image's own skills; an id injects that uploaded overlay.
  const [useActiveSkill, setUseActiveSkill] = useState(draft?.useActiveSkill ?? false);
  const [skillOverlay, setSkillOverlay] = useState(draft?.skillOverlay ?? { overlayId: "", compare: false });
  const [activeStudioLoads, setActiveStudioLoads] = useState<ReadonlySet<string>>(
    () => new Set(),
  );
  const onStudioLoadActive = (gatewayAlias: string, active: boolean) =>
    setActiveStudioLoads((prev) => {
      if (prev.has(gatewayAlias) === active) return prev;
      const next = new Set(prev);
      if (active) next.add(gatewayAlias);
      else next.delete(gatewayAlias);
      return next;
    });
  // Keyed by form, not model: two target cards on one model each have a form.
  const [pendingSampling, setPendingSampling] = useState<ReadonlyMap<string, string>>(
    () => new Map(),
  );
  const onModelSamplingPending = (
    gatewayAlias: string,
    pending: boolean,
    formId: string,
  ) =>
    setPendingSampling((prev) =>
      withSamplingPending(prev, formId, gatewayAlias, pending),
    );
  // 194: default budget is 1 automatic retry, matching the server default. A version that starts its own agents
  // would run and bill its whole team again, so a person asks for that.
  const [retriesPicked, setAutomaticRetries] = useState<number | null>(draft?.automaticRetries ?? null);
  const automaticRetries = retriesPicked ?? (lineup.hasPackage ? 0 : 1);
  const [pickedLane, setRunLane] = useState<RunLane | null>(locked?.lane ?? draft?.runLane ?? null);
  const [provisioning, setProvisioning] = useState(draft?.provisioning ?? "");
  const [activeTeamLoads, setActiveTeamLoads] = useState<ReadonlySet<string>>(() => new Set());
  const [isSubmitting, setIsSubmitting] = useState(false);
  // A launch captures the selection it was given; the owning page holds it until done.
  useEffect(() => {
    onLaunchingChange?.(isSubmitting);
  }, [isSubmitting, onLaunchingChange]);
  // An unmounted launcher can no longer report its outcome, so it releases the lock.
  useEffect(() => () => onLaunchingChange?.(false), [onLaunchingChange]);
  const [error, setError] = useState<Error | null>(null);
  const [launched, setLaunched] = useState<readonly string[]>([]);
  const [launchNotice, setLaunchNotice] = useState<string | null>(null);
  // The key of the last unsettled launch, reused only for that exact request.
  const idempotencyKeys = useRef(new Map<string, string>());
  /** Parts of the last launch that started while another failed, so a retry never starts them twice. */
  const started = useRef<ReadonlyMap<string, readonly RunGroup[]>>(new Map());
  const laneReadiness = useExecutionLanes(devUserId);
  const controlledSelectionKey = resultKey ?? (taskSelection
    ? JSON.stringify(
        taskSelection.mode === "all"
          ? ["all"]
          : ["subset", ...taskSelection.taskIds],
      )
    : null);
  const previousControlledSelectionKey = useRef(controlledSelectionKey);
  // A response lands only while mounted and on the selection it was launched for.
  const mounted = useRef(true);
  const currentSelectionKey = useRef(controlledSelectionKey);
  const studioAliasHandoff = useStudioAliasHandoff(
    vault.resources.endpoints ?? [],
    [...targets.map((target) => target.providerModelId), ...lineup.aliases, judge.judgeModel],
    `${devUserId}:${controlledSelectionKey}`,
  );
  const endpoints = studioAliasHandoff.endpoints;
  const studioJudgeModels = useStudioModelBindings(endpoints, [...lineup.aliases, judge.judgeModel], `${devUserId}:${controlledSelectionKey}`);
  const teamModelActions = {
    setSampling: vault.actions?.["endpoints.setSampling"], load: vault.actions?.["endpoints.load"],
    unload: vault.actions?.["endpoints.unload"], loadProgress: vault.actions?.["endpoints.loadProgress"],
  };
  const teamModels = collectTeamModelSettings({
    teams: lineup.chosen, judgeBackend: lineup.aliases.includes(judge.judgeModel) ? judge.judgeBackend : "",
    judgeModel: judge.judgeModel, endpoints, studioBindings: studioJudgeModels, actions: teamModelActions,
    disabled: !lineup.aliases.length, editedElsewhere: targets.map((target) => target.providerModelId),
  });
  const reloading = new Set([
    ...activeStudioLoads, ...teamModels.flatMap((entry) => activeTeamLoads.has(entry.key) ? entry.aliases : []),
  ]);
  const currentStudioPicks = useRef({ targets, judgeModel: judge.judgeModel });
  const page = tasks.data;
  const rows = page?.items ?? [];
  const people = usePersonNames(rows.map((task) => task.org));
  const totalTasks = controlled
    ? (controlledTotalCount ?? 0)
    : (page?.total ?? 0);
  const liveCount = controlled
    ? (controlledSelectedCount ?? 0)
    : selectionMode === "all"
      ? totalTasks
      : selectedIds.size;
  // A join's launch claims the tasks its count came from, so a live count falls to 0 as it runs;
  // the count it started with stands while its selection does. Review finding shown invalid:
  // campaign-join's `approved` is the cap a retry sends, not the count shown here, and its form
  // closes on success, so no zero shows after a launch.
  const [held, setHeld] = useState<{ count: number; key: string | null } | null>(null);
  const selectedCount = held && held.key === controlledSelectionKey ? held.count : liveCount;
  const ordinaryCount = hasTeams ? Math.max(0, selectedCount - teamIds.size) : selectedCount;
  const teamLaunches = hasTeams ? lineup.launches() : [];
  const plannedTrials = (ordinaryCount * targets.length + (hasTeams ? teamIds.size : 0)) * rounds;
  const confirmedDelisted = useDelistedTargetConfirmation(
    devUserId,
    roster,
    targets,
  );
  // Undefined until GET /credentials has answered; cached rows survive a
  // later refetch error (see useRunSetupController).
  const credentialSnapshot = judge.vaultCredentials;
  // A comparison's caps are its total; the server splits them across versions.
  const comparedVersions = siblingRunGroups(targets).length;
  const comparesSkills = Boolean(skillOverlay.compare && skillOverlay.overlayId && comparedVersions <= 1);
  const runsPerGroup = promptArms || comparesSkills ? 2 : 1;
  const comparedRuns = runsPerGroup * (runsPerGroup === 2 ? Math.max(comparedVersions, 1) : comparedVersions);
  /** Run groups one launch makes, which share its concurrency cap. */
  const launchRuns = (hasSingles ? Math.max(comparedRuns, 1) : 0) + teamLaunches.length;
  // Review finding (send these as "all" past the subset limit) shown invalid: "all" would run the agent picked
  // here on the team tasks too. Beside a team they go by id, under the limit any part of a benchmark has.
  const ordinaryIds = hasTeams
    ? selectedTasks.flatMap(({ id }) => teamIds.has(id) ? [] : [id])
    : taskSelection?.mode === "subset" ? taskSelection.taskIds : [];
  // A pick that turns runnable again can take a page's subset past the cap.
  const overCap =
    ordinaryIds.length > MAX_SUBSET_TASKS
      ? `Over the ${MAX_SUBSET_TASKS}-task subset limit: remove ${
          ordinaryIds.length - MAX_SUBSET_TASKS
        } to launch.`
      : null;
  // Each version runs twice with prompt arms, and a comparison takes at most 4 runs.
  const armsOverCap =
    promptArms && comparedVersions > 2
      ? `Running edited against committed prompts takes at most 2 versions: remove ${
          comparedVersions - 2
        } to launch.`
      : null;
  const refusal =
    (campaign && targets.some((target) => !target.credentialId)
      ? "A campaign runs on your own API key or sign-in."
      : null) ??
    overCap ??
    (promptArms && teamIds.size > 0
      ? `A prompt comparison runs one agent. Remove the ${teamIds.size} team ${teamIds.size === 1 ? "task" : "tasks"} to launch.`
      : null) ??
    (promptArms?.qaProposalId && comparedVersions > 1
      ? "Task QA comparisons require exactly one target version. Remove extra versions to launch the committed and edited arms."
      : null) ??
    armsOverCap ??
    (hasTeams ? lineup.refusal ?? samplingPendingRefusal(
      lineup.aliases.map((providerModelId) => ({ harness: "", providerModelId })), pendingSampling) : null) ??
    pickedRowRefusal(targets, agents.rows, agents.rowErrors) ??
    siblingDuplicateRefusal(roster, targets) ??
    (!hasSingles ? [] : chosenTargets.length === 0 ? [chosenTargets] : siblingRunGroups(chosenTargets))
      .map((group) =>
        resolveRunTargetRefusal(roster, group, confirmedDelisted, credentialSnapshot),
      )
      .find(Boolean) ??
    // Raw (possibly-undefined) resource, not the `[]` fallback below: the
    // gate must distinguish "still loading" from "resolved, none registered".
    credentialListingRefusal(roster, targets, credentialListings) ??
    studioLoadRefusal(roster, targets, vault.resources.endpoints ? endpoints : undefined, activeStudioLoads) ??
    samplingPendingRefusal(targets, pendingSampling) ??
    // A launch of teams alone asks only what its own graders need of the judge, in `lineup.refusal`.
    (hasSingles ? judge.judgeCatalogRefusal : null) ??
    // Review findings shown invalid: a loaded catalog is never empty (see the seeding effect below), so that
    // effect always runs and this wait ends; the text is the refusal that shipped in cd298abb1e, so the
    // in-app guide gains no new check.
    (judgeRestored ? null : "Wait for the judge catalog to load.") ??
    (hasSingles ? judgeConfigurationRefusal(
      judge.judgeSources,
      judge.judgeBackend,
      judge.judgeModel,
      judge.judgeEffort,
      judge.judgeCredentialId,
    ) : null) ??
    judgeRouteRefusal(
      judge.judgeSources,
      judge.judgeBackend,
      roster,
      targets,
      judge.judgeCredentialId,
    );
  // 423: the worker loads an unloaded Studio target; say what loads and what it evicts.
  const loadNotices = useMemo(
    () =>
      studioLoadNotices(roster, targets, vault.resources.endpoints ? endpoints : undefined, judge.judgeModel),
    [roster, targets, vault.resources.endpoints, endpoints, judge.judgeModel],
  );
  const loadNoticeText =
    [...new Set([...loadNotices.map(studioLoadNoticeText), ...(hasTeams ? lineup.notices : [])])].join(" ") || null;
  const lanes = laneReadiness.data?.lanes ?? [];
  // A team opens on the first lane that can run it, since most lanes cannot.
  const runLane = hasTeams && !locked ? teamLane(lineup, lanes, pickedLane) : pickedLane;
  const selectedLaneStatus =
    lanes.find((lane) => lane.provider === runLane) ?? null;
  // 429: a subscription target or judge pre-fills the cap; every route shows it.
  const subscriptionTargets = targets.filter(
    (target) => target.credentialSource === "byo_oauth",
  );
  // Codex P2 (433): a subscription judge caps concurrency the same way, even
  // when every ordered target rides an API key or a platform route.
  const judgeCredential = judge.judgeChoices.find(
    (candidate) => candidate.id === judge.judgeCredentialId,
  );
  const hasSubscriptionJudge = judgeCredential?.credentialSource === "byo_oauth";
  const hasSubscriptionTarget =
    subscriptionTargets.length > 0 || hasSubscriptionJudge;
  let subscriptionDefaultMaxConcurrency: number | null = null;
  for (const target of subscriptionTargets) {
    const agent = cardRow(roster, target);
    const choice = agent?.credentialChoices?.find(
      (candidate) => candidate.credentialId === target.credentialId,
    );
    if (choice?.defaultMaxConcurrency) {
      subscriptionDefaultMaxConcurrency = choice.defaultMaxConcurrency;
      break;
    }
  }
  // 442: a subscription judge carries its own registry default; a target's wins.
  if (subscriptionDefaultMaxConcurrency === null && hasSubscriptionJudge) {
    subscriptionDefaultMaxConcurrency = judgeCredential?.defaultMaxConcurrency ?? null;
  }
  // 429: an untouched cap follows its source, the subscription registry default or none.
  const maxConcurrency =
    maxConcurrencyInput ??
    (hasSubscriptionTarget && subscriptionDefaultMaxConcurrency
      ? String(subscriptionDefaultMaxConcurrency)
      : "");
  const maxConcurrencyRefusal =
    maxConcurrency &&
    (!Number.isSafeInteger(Number(maxConcurrency)) || Number(maxConcurrency) < 1)
      ? "Enter a positive whole number for the concurrency cap."
      : maxConcurrency && launchRuns > 1 && Number(maxConcurrency) < launchRuns
        ? `A cap of ${maxConcurrency} cannot be shared across the ${launchRuns} ${teamLaunches.length ? "run groups" : "compared versions"}; raise it.`
        : null;
  const laneRefusal =
    laneReadiness.error && lanes.length === 0
      ? laneReadiness.error.message
      : runLane === null
      ? lanes.length > 0
        ? `Choose ${lanes.map((lane) => lane.label).join(", ")}.`
        : "Choose an execution lane."
      : laneReadiness.isPending
        ? "Checking execution lane readiness…"
        : laneReadiness.error
          ? laneReadiness.error.message
          : hasTeams && selectedLaneStatus && !lineup.fitsLane(selectedLaneStatus)
            ? `${selectedLaneStatus.label} cannot run the selected teams.`
          : (selectedLaneStatus?.ready || selectedLaneStatus?.canPrepare)
            ? null
            : (selectedLaneStatus?.reason ?? "Selected execution lane is unavailable.");
  const pageStart = page && page.items.length > 0 ? page.offset + 1 : 0;
  const pageEnd = page ? page.offset + page.items.length : 0;
  const hasPreviousTasks = Boolean(page && page.offset > 0);
  const hasNextTasks = Boolean(page && pageEnd < page.total);
  const previousTaskOffset = page ? Math.max(0, page.offset - page.limit) : 0;
  const nextTaskOffset = page ? page.offset + page.limit : 0;

  useLayoutEffect(() => {
    currentSelectionKey.current = controlledSelectionKey;
    currentStudioPicks.current = { targets, judgeModel: judge.judgeModel };
  }, [controlledSelectionKey, judge.judgeModel, targets]);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  // A join takes the campaign's judge, which its form then fixes, and a free launch its kept one,
  // read once the catalog loads. Review finding shown invalid: `/judges/models` sends one row per
  // judge provider, so a loaded list is never empty, and a loading or failed one already blocks the launch.
  const judgeSeeded = useRef(false);
  const { judgeSources, pickJudgeBackend, pickJudgeModel, setJudgeEffort, setJudgeCredentialId } = judge;
  useEffect(() => {
    if ((!locked && !keptJudge) || judgeSeeded.current || judgeSources.length === 0) return;
    judgeSeeded.current = true;
    const pick = locked ? judgePickFromEnvironment(locked.judge, judgeSources) : keptJudge;
    setJudgeRestored(true);
    if (!pick) return;
    pickJudgeBackend(pick.backend);
    pickJudgeModel(pick.model);
    setJudgeEffort(pick.effort);
    // An empty kept credential is a choice too (no key of the user's), so it restores over the default.
    if (!locked && keptJudge) setJudgeCredentialId(keptJudge.credentialId);
  }, [locked, keptJudge, judgeSources, pickJudgeBackend, pickJudgeModel, setJudgeEffort, setJudgeCredentialId]);

  const { judgeBackend, judgeModel, judgeEffort, judgeCredentialId } = judge;
  // Review finding shown invalid (2026-11-11): a card holds at most one catalog row (about 1 KB on
  // OpenRouter), so a draft is a few KB against the 5 MB session quota and needs no trimming.
  useEffect(() => {
    if (locked) return;
    writeLaunchDraft(draftSlot, {
      targets: rawTargets, rounds, maxConcurrency: maxConcurrencyInput, useActiveSkill,
      skillOverlay, automaticRetries: retriesPicked, runLane: pickedLane, provisioning, lineup: lineup.picks,
      judge: judgeRestored || !keptJudge
        ? { backend: judgeBackend, model: judgeModel, effort: judgeEffort, credentialId: judgeCredentialId }
        : keptJudge,
    });
  }, [locked, draftSlot, rawTargets, rounds, maxConcurrencyInput, useActiveSkill, skillOverlay,
    retriesPicked, pickedLane, provisioning, lineup.picks, judgeRestored, keptJudge, judgeBackend, judgeModel, judgeEffort, judgeCredentialId]);

  useEffect(() => {
    if (previousControlledSelectionKey.current === controlledSelectionKey) {
      return;
    }
    previousControlledSelectionKey.current = controlledSelectionKey;
    idempotencyKeys.current.clear();
    started.current = new Map();
    setError(null);
    setLaunched([]);
    setLaunchNotice(null);
  }, [controlledSelectionKey]);

  // This event helper invokes the callback directly; it is not a React state updater.
  function changeIntent(change: () => void) {
    idempotencyKeys.current.clear();
    setError(null);
    setLaunched([]);
    setLaunchNotice(null);
    change();
  }

  function toggleTask(taskId: string) {
    changeIntent(() => {
      const next = new Set(selectedIds);
      if (next.has(taskId)) next.delete(taskId);
      else if (next.size < MAX_SUBSET_TASKS) next.add(taskId);
      setSelectedIds(next);
    });
  }

  function chooseSelectionMode(mode: TaskSelectionMode) {
    changeIntent(() => {
      setSelectionMode(mode);
      if (mode === "subset") setTaskOffset(0);
    });
  }

  const studioSave = useRef<StudioSave | null>(null);
  const pendingStudioRefreshes = useRef(new Set<PendingStudioRefresh>());
  const unverifiedStudioModels = useRef(new Map<string, SupersededStudioRefresh>());
  const unresolvedPrefixEndpoints = useRef(new Map<string, Set<string>>());

  /** Reuse the awaited endpoint list for the REST fallback when its query is active. */
  const freshRestEndpoints = () =>
    freshStudioEndpoints(queryClient, queryKeys.endpoints(devUserId), studioAliasHandoff.reconcile);

  /** Apply one verified owner-detail snapshot to handoff state, launch tracking, and selected aliases. */
  const applyEndpointDetail = (
    current: ModelEndpoint,
    save: StudioSave | null,
    modelsToReconcile: readonly ReconcileModelSpec[],
  ) =>
    applyStudioEndpointDetail({
      current,
      save,
      modelsToReconcile,
      endpoints,
      unverifiedStudioModels: unverifiedStudioModels.current,
      rememberAlias: studioAliasHandoff.remember,
      rekeyAliases: (aliases) => {
        // The user can choose a different judge while a manual save awaits detail.
        const { targets: currentTargets, judgeModel } = currentStudioPicks.current;
        const judgeAlias = aliases.get(judgeModel);
        const rekeyed = Boolean(
          judgeAlias
          || currentTargets.some((target) => target.providerModelId && aliases.has(target.providerModelId)),
        );
        setTargets((previousTargets) => previousTargets.map((target) => {
          const alias = target.providerModelId && aliases.get(target.providerModelId);
          return alias ? { ...target, providerModelId: alias } : target;
        }));
        if (judgeAlias) judge.pickJudgeModel(judgeAlias);
        return lineup.rekey(aliases) || rekeyed;
      },
    });

  /** Reconcile the model's new alias before a settings save can release a launch. */
  const refreshStudioSettings = (endpointId: string, selectedModel: EndpointModel, extraPreviousAliases?: readonly string[]) =>
    refreshStudioEndpointSettings({
      endpointId,
      selectedModel,
      extraPreviousAliases,
      endpoints,
      isMounted: () => mounted.current,
      isSelectionStale: () => currentSelectionKey.current !== controlledSelectionKey,
      freshRestEndpoints,
      fetchEndpoint,
      studioSave,
      pendingStudioRefreshes: pendingStudioRefreshes.current,
      unverifiedStudioModels: unverifiedStudioModels.current,
      applyEndpointDetail,
    });

  /** Apply settings and submit each compatible sibling group under one launch key. */
  async function launch() {
    if (!runLane || laneRefusal || maxConcurrencyRefusal) return;
    // Refresh the picker on submit. The API checks the selected lane before launching.
    void laneReadiness.refetch();
    const groups = siblingRunGroups(targets);
    const configuredGroups = groups.map((group) =>
      configuredRunRequest({
      roster,
      selectedTargets: group,
      judgeSources: judge.judgeSources,
      judgeBackend: judge.judgeBackend,
      judgeModel: judge.judgeModel,
      judgeEffort: judge.judgeEffort,
      judgeCredentialId: judge.judgeCredentialId,
      judgeCatalogRefusal: judge.judgeCatalogRefusal,
      sandboxProvider: runLane,
      }),
    );
    if (configuredGroups.some((configured) => !configured)) return;
    if (selectedCount === 0 || refusal) return;
    const cap = maxConcurrency ? Number(maxConcurrency) : undefined;
    const machine = {
      sandbox: runLane,
      ...(provisioning && selectedLaneStatus?.takesProvisioningModel && !campaign
        ? { sandboxProvisioningModel: provisioning as ProvisioningModel } : {}),
    };
    const launchedFor = controlledSelectionKey;
    const stale = () => !mounted.current || currentSelectionKey.current !== launchedFor;
    const runFor = (
      configured: NonNullable<(typeof configuredGroups)[number]>,
      group: readonly RunTargetSelection[],
    ): SubmitRunGroupInput["run"] => ({
      ...(typeof configured.selection === "string"
        ? {
            agents: [configured.selection],
            ...(configured.model ? { models: [configured.model] } : {}),
          }
        : {
            targets: configured.selection.map((target) => ({
              harness: target.harness,
              providerModelId: target.providerModelId ?? "",
            })),
          }),
      ...(configured.agentOptions
        ? { agentOptions: configured.agentOptions }
        : {}),
      ...(configured.gateway ? { gateway: configured.gateway } : {}),
      ...(configured.credentialId
        ? { credentialId: configured.credentialId }
        : {}),
      ...(configured.judgeCredentialId
        ? { judgeCredentialId: configured.judgeCredentialId }
        : {}),
      ...(configured.env ? { env: configured.env } : {}),
      nAttempts: rounds,
      ...(cap ? { maxConcurrency: capShare(cap, launchRuns, 0, launchRuns - teamLaunches.length) } : {}),
      ...(configured.compaction ? { compaction: configured.compaction } : {}),
      ...(Object.keys(harnessVersionsFor(roster, group)).length > 0
        ? { harnessVersions: harnessVersionsFor(roster, group) }
        : {}),
      automaticRetryMaxRetries: automaticRetries,
      ...machine,
    });
    const chosen =
      (hasTeams ? { mode: "subset" as const, taskIds: ordinaryIds } : taskSelection) ??
      (selectionMode === "all"
        ? ({ mode: "all" } as const)
        : { mode: "subset" as const, taskIds: [...selectedIds] });
    // Sorted like the server's canonical intent, so a re-ticked subset matches.
    const selection =
      chosen.mode === "subset"
        ? { mode: "subset" as const, taskIds: [...chosen.taskIds].sort() }
        : chosen;
    const launches = configuredGroups.map((configured, index) =>
      runFor(configured!, groups[index] ?? []),
    );
    /** *run* with the chosen skill overlay's id, or unchanged for the image's skills. */
    const overlaid = (run: SubmitRunGroupInput["run"]) =>
      skillOverlay.overlayId ? { ...run, skillOverlayId: skillOverlay.overlayId } : useActiveSkill ? { ...run, useActiveSkill: true } : run;
    const requests = promptArms
      ? launches.flatMap((run) => [
          promptArms.committedOverlayId
            ? { ...run, skillOverlayId: promptArms.committedOverlayId }
            : run,
          {
            ...run,
            ...(promptArms.editedOverlayId ? { skillOverlayId: promptArms.editedOverlayId } : {}),
            taskDrafts: promptArms.taskDrafts,
          },
        ])
      : comparesSkills
        ? [launches[0]!, overlaid(launches[0]!)]
        : launches.map(overlaid);
    const parts: LaunchPart[] = [
      ...(hasSingles ? [{ label: "Single-agent tasks", selection, requests }] : []),
      ...teamLaunches.map((team, index): LaunchPart => ({
        label: lineup.teams.flatMap(({ task }) => team.taskIds.includes(task.id) ? [task.title] : []).join(", "),
        selection: { mode: "subset", taskIds: [...team.taskIds].sort() },
        requests: [{
          ...teamGroupRun(team), nAttempts: rounds, automaticRetryMaxRetries: automaticRetries, ...machine,
          ...(cap ? { maxConcurrency: capShare(cap, launchRuns, launchRuns - teamLaunches.length + index) } : {}),
        }],
      })),
    ];
    setHeld({ count: selectedCount, key: controlledSelectionKey });
    setIsSubmitting(true);
    setError(null);
    const created: RunGroup[] = [];
    const save = createStudioSave();
    studioSave.current = save;
    try {
      const verified = await verifyLaunchStudioRefreshes({
        // One server may load one model per run group, so each group is checked alone.
        groups: [...groups, ...teamLaunches.map(({ seats }) => Object.values(seats ?? {}).filter((pick) => "harness" in pick))],
        judgeBackend: judge.judgeBackend,
        judgeModel: judge.judgeModel,
        endpoints,
        freshRestEndpoints,
        saveModelSettings: modelSettings.save,
        pendingStudioRefreshes: pendingStudioRefreshes.current,
        unverifiedStudioModels: unverifiedStudioModels.current,
        unresolvedPrefixEndpoints: unresolvedPrefixEndpoints.current,
        save,
        stale,
        fetchEndpoint,
        applyEndpointDetail,
      });
      if (!verified) return;
      const baseEndpoints = freshRestEndpoints() ?? endpoints;
      const mergedEndpoints = [
        ...baseEndpoints.map((endpoint) => save.endpoints.get(endpoint.id) ?? endpoint),
        ...[...save.endpoints.values()].filter(/** Append verified endpoints absent from the feed snapshot. */ (endpoint) =>
          !baseEndpoints.some((existing) => existing.id === endpoint.id)),
      ];
      const studioJudge = judge.judgeBackend && findStudioLoadModel(mergedEndpoints, judge.judgeModel);
      if (studioJudge && !studioJudge.model.judgeCertified) {
        throw new Error("The Studio judge needs certification after its settings changed. Open Servers, choose Certify judge for this model, then retry launch.");
      }
      if (stale()) return;
      const landed = new Map<string, readonly RunGroup[]>();
      const failures: { part: LaunchPart; cause: Error }[] = [];
      for (const part of parts) {
        const fingerprint = await partFingerprint(part);
        try {
          const groups = started.current.get(fingerprint) ?? await submitPart(part, fingerprint);
          if (!started.current.has(fingerprint)) created.push(...groups);
          landed.set(fingerprint, groups);
        } catch (cause) {
          failures.push({ part, cause: cause instanceof Error ? cause : new Error("Run group launch failed") });
        }
        if (stale()) break;
      }
      // A part that landed keeps its key until every part has, so a launch repeated after a reload replays it.
      if (landed.size === parts.length) for (const fingerprint of landed.keys()) forget(fingerprint);
      if (stale()) return;
      for (const group of created) {
        queryClient.setQueryData(["run-group", devUserId, group.groupId], group);
      }
      setLaunched([...landed.values()].flatMap((groups) => groups[0]?.groupId ?? []));
      if (created.length > 0) onLaunched?.(created);
      started.current = failures.length > 0 ? landed : new Map();
      if (failures.length > 0) {
        // One refusal keeps its own kind, which marks the card it is about.
        throw parts.length === 1 ? failures[0]!.cause
          : new Error(failures.map(({ part, cause }) => `${part.label}: ${cause.message}`).join("\n"));
      }
      setLaunchNotice(
        parts.length > 1
          ? `Submitted ${[...landed.values()].flat().length} run groups. Trials start as capacity becomes available.`
          : created.length > 1
          ? `Submitted ${created.length} linked run groups to compare ${promptArms ? "committed prompts with edited prompts" : comparesSkills ? "the image's skills with the uploaded ones" : "harness versions"}. Trials start as capacity becomes available.`
          : null,
      );
    } catch (cause) {
      if (stale()) return;
      setError(cause instanceof Error ? cause : new Error("Run group launch failed"));
    } finally {
      if (studioSave.current === save) studioSave.current = null;
      if (created.length > 0) {
        void Promise.all([
          queryClient.invalidateQueries({
            queryKey: ["run-groups", devUserId, sourceKey(source)],
          }),
          queryClient.invalidateQueries({ queryKey: ["runs"] }),
        ])
          .catch(() => undefined);
      }
      // Launch stays disabled until the request settles, even after a selection change.
      setIsSubmitting(false);
      setHeld(null);
    }
  }

  // Review note (PR 1368): `origin` stays out on purpose. A retry after a lost response must
  // replay the runs it may have started, which did test that change; a new key pays twice.
  /** What makes a part the same launch again. */
  const partFingerprint = ({ selection, requests }: LaunchPart) =>
    requestDigest(JSON.stringify({ selection, requests, campaign: campaign?.intent }));

  /** One slot per exact request, so another launch or tab never touches this one. */
  const pendingSlotOf = (fingerprint: string) =>
    `ge.pending-launch:${devUserId}:${sourceKey(source)}:${fingerprint.slice(0, 16)}`;

  /** Let the same request be launched anew. */
  function forget(fingerprint: string) {
    writePendingLaunch(pendingSlotOf(fingerprint), null);
    idempotencyKeys.current.delete(fingerprint);
  }

  /** Submit one part under a key that a retry of this exact request reuses; a campaign makes no group. */
  async function submitPart({ selection, requests }: LaunchPart, fingerprint: string): Promise<readonly RunGroup[]> {
    const pendingSlot = pendingSlotOf(fingerprint);
    // A launch whose response was lost, even across a reload, replays under its key.
    const decideKey = () => {
      const pending = readPendingLaunch(pendingSlot);
      const decided = pending?.fingerprint === fingerprint
        ? pending.key : (idempotencyKeys.current.get(fingerprint) ?? crypto.randomUUID());
      idempotencyKeys.current.set(fingerprint, decided);
      writePendingLaunch(pendingSlot, { key: decided, fingerprint, savedAt: Date.now() });
      return decided;
    };
    // Another tab deciding the same request waits here, then reuses this key.
    const key =
      typeof navigator !== "undefined" && navigator.locks
        ? await navigator.locks.request(pendingSlot, async () => decideKey())
        : decideKey();
    try {
      if (campaign) {
        await campaign.submit(requests[0]!, key);
        return [];
      }
      if (requests.length > 1) {
        const { groups } = await submitComparison({
          source,
          selection,
          idempotencyKey: key,
          runs: requests,
          qaProposalId: promptArms?.qaProposalId,
          // Verdicts read every run against the first, so only one pair tests the origin.
          origin: requests.length === 2 ? promptArms?.origin : undefined,
        });
        return groups;
      }
      return [await submitRunGroup({ source, selection, idempotencyKey: key, run: requests[0]! })];
    } catch (cause) {
      // Only an API refusal proves nothing launched; otherwise the key waits for a retry.
      if (cause instanceof ApiRequestError && cause.status < 500) writePendingLaunch(pendingSlot, null);
      throw cause;
    }
  }

  const refusedVersionIndex = error instanceof HarnessVersionRequestError
    ? harnessVersionRefusalIndex(error.refusal, roster, targets, runsPerGroup)
    : -1;

  return (
    <section className="border-b border-border-soft p-3.5" aria-label="Launch benchmark">
      <div className="mb-3 flex flex-wrap items-center gap-3">
        <h2 className="section-label">{campaign?.action ?? "Launch benchmark"}</h2>
        <span className="font-mono text-[11px] text-muted">
          {selectedCount} of {totalTasks} tasks selected
        </span>
      </div>

      {controlled ? null : (
        <fieldset
          className="mb-3 flex flex-wrap items-center gap-3 font-mono text-[11px] text-muted"
          aria-label="Task selection mode"
          disabled={isSubmitting}
        >
          <label className="flex items-center gap-1.5">
            <input
              type="radio"
              name="task-selection-mode"
              checked={selectionMode === "all"}
              onChange={() => chooseSelectionMode("all")}
            />
            All tasks
          </label>
          <label className="flex items-center gap-1.5">
            <input
              type="radio"
              name="task-selection-mode"
              checked={selectionMode === "subset"}
              onChange={() => chooseSelectionMode("subset")}
            />
            Subset tasks
          </label>
          {selectionMode === "subset" ? (
            <span>Choose up to {MAX_SUBSET_TASKS} tasks.</span>
          ) : null}
        </fieldset>
      )}

      {controlled ? null : tasks.isPending ? (
        <p className="font-mono text-[11px] text-faint">loading tasks…</p>
      ) : tasks.error ? (
        <p role="alert" className="font-mono text-[11px] text-err">
          {tasks.error.message}
        </p>
      ) : selectionMode === "subset" ? (
        <div className="mb-3">
          <div className="mb-2 flex items-center gap-2 font-mono text-[11px] text-faint">
            <span>
              {pageStart}–{pageEnd} of {totalTasks}
            </span>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={!hasPreviousTasks || tasks.isFetching || isSubmitting}
              onClick={() => setTaskOffset(previousTaskOffset)}
            >
              Previous tasks
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={!hasNextTasks || tasks.isFetching || isSubmitting}
              onClick={() => setTaskOffset(nextTaskOffset)}
            >
              Next tasks
            </Button>
          </div>
          <fieldset
            className="grid max-h-40 gap-1 overflow-y-auto"
            aria-label="Tasks"
            disabled={isSubmitting}
          >
            {rows.map((task) => {
              const selected = selectedIds.has(task.id);
              return (
                <label
                  key={task.id}
                  className="flex items-center gap-2 text-[12px]"
                  title={rawTitle(task.org, task.name, people.data)}
                >
                  <input
                    type="checkbox"
                    checked={selected}
                    disabled={!selected && selectedIds.size >= MAX_SUBSET_TASKS}
                    onChange={() => toggleTask(task.id)}
                  />
                  {task.title} — <OrgSlot org={task.org} people={people.data} />/{task.name} v{task.version}
                </label>
              );
            })}
          </fieldset>
        </div>
      ) : null}

      {!controlled &&
      selectionMode === "subset" &&
      selectedIds.size >= MAX_SUBSET_TASKS ? (
        <p className="mb-2 font-mono text-[11px] text-warn">
          The 500-task subset limit is reached. Remove one to choose another.
        </p>
      ) : null}

      {agents.error ? (
        <div className="mb-3 flex items-center gap-2">
          <p role="alert" className="font-mono text-[11px] text-err">
            {agents.error.message}
          </p>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={agents.isFetching}
            onClick={() => void agents.refetch()}
          >
            Retry harnesses
          </Button>
        </div>
      ) : null}

      <div
        role="group"
        aria-label="Benchmark launch steps"
        className="mb-3 grid max-w-5xl gap-6"
      >
        <div className="grid items-start gap-6 lg:grid-cols-2">
          {/* A roster takes the whole width, so a seat's editor opens beside the list. */}
          <fieldset className={cn("min-w-0 grid gap-3", hasTeams && "lg:col-span-2")}>
            <legend className="mb-3 text-sm font-semibold text-text">Agent</legend>
            {hasTeams && hasSingles ? <h3 className="text-xs text-muted">{ordinaryCount} single-agent {ordinaryCount === 1 ? "task" : "tasks"}</h3> : null}
            {hasSingles ? <AgentSelector
              agents={selectorAgents}
              rows={pickerRows}
              rowErrors={agents.rowErrors}
              versionFallbackRows={versionFallbackRows}
              unreadable={agents.unreadable}
              targets={targets}
              onTargetsChange={(next, keysChosen) =>
                changeIntent(() => setTargets(asPickedCards(next, targets, rawTargets, keysChosen)))}
              isLoading={agents.isPending || isSubmitting}
              devUserId={devUserId}
              credentials={credentialSnapshot}
              endpoints={endpoints}
              onLoadStudioModel={vault.actions["endpoints.load"]}
              onUnloadStudioModel={vault.actions["endpoints.unload"]}
              onLoadStudioProgress={vault.actions["endpoints.loadProgress"]}
              onStudioLoadSettled={refreshStudioSettings}
              onSetModelSampling={vault.actions["endpoints.setSampling"]}
              onModelSamplingPending={onModelSamplingPending}
              onModelSettingsReady={modelSettings.register}
              onStudioLoadActive={onStudioLoadActive}
              onCredentialListingsChange={setCredentialListings}
              pickHarnessVersions
              harnessVersionError={error && refusedVersionIndex >= 0
                ? { index: refusedVersionIndex, message: error.message }
                : undefined}
              maxTargets={campaign ? 1 : undefined}
              ownRoutesOnly={Boolean(campaign)}
              targetLocked={Boolean(locked)}
              onLoadAgentModels={agents.loadAgentModels}
              heldAgentModels={agents.heldAgentModels}
            /> : null}
            {hasTeams && hasSingles ? <h3 className="text-xs text-muted">{teamIds.size} team {teamIds.size === 1 ? "task" : "tasks"}</h3> : null}
            {hasTeams ? <>
              <TeamLineup lineup={lineup} user={devUserId} endpoints={endpoints} activeStudioLoads={reloading} disabled={isSubmitting} />
              <TeamModelSettingsPanel
                entries={teamModels}
                actions={teamModelActions}
                onModelSettingsReady={modelSettings.register}
                onModelSamplingPending={onModelSamplingPending}
                onStudioLoadSettled={refreshStudioSettings}
                onStudioLoadActive={(key, active) => setActiveTeamLoads((previous) => {
                  if (previous.has(key) === active) return previous;
                  const next = new Set(previous);
                  if (active) next.add(key);
                  else next.delete(key);
                  return next;
                })}
              />
            </> : null}
          </fieldset>
          <fieldset data-launch-step="judge" className="min-w-0 grid gap-3">
            <legend className="mb-3 text-sm font-semibold text-text">Grading</legend>
            <JudgeControls
              judgeCredentialId={judge.judgeCredentialId}
              onPickJudgeCredential={(id) =>
                changeIntent(() => judge.setJudgeCredentialId(id))
              }
              judgeBackend={judge.judgeBackend}
              onPickJudgeBackend={(backend) =>
                changeIntent(() => judge.pickJudgeBackend(backend))
              }
              judgeModel={judge.judgeModel}
              onPickJudgeModel={(model) =>
                changeIntent(() => judge.pickJudgeModel(model))
              }
              judgeEffort={judge.judgeEffort}
              onPickJudgeEffort={(effort) =>
                changeIntent(() => judge.setJudgeEffort(effort))
              }
              judgeChoices={judge.judgeChoices}
              judgeSources={judge.judgeSources}
              judgeCatalogLoading={judge.judgeCatalogLoading}
              judgeCatalogError={judge.judgeCatalogError}
              onRetryJudgeCatalog={() => void judge.retryJudgeCatalog()}
              judgeCredentialsLoading={judge.judgeCredentialsLoading}
              judgeCredentialsError={judge.judgeCredentialsError}
              onRetryJudgeCredentials={() => void judge.retryJudgeCredentials()}
              disabled={isSubmitting}
              judgeLocked={Boolean(locked)}
              {...(hasSingles ? {} : lineup.judgeDefaults)}
            />

            {(() => {
              const onSave = vault.actions["endpoints.setSampling"];
              const onLoad = vault.actions["endpoints.load"];
              const onUnload = vault.actions["endpoints.unload"];
              const onLoadProgress = vault.actions["endpoints.loadProgress"];
              if (!onSave || !onLoad || !onUnload || !onLoadProgress) return null;
              const found = studioJudgeModels.get(judge.judgeModel);
              if (!judge.judgeBackend || !found || lineup.aliases.includes(judge.judgeModel) || targets.some((target) =>
                target.providerModelId === found.model.gatewayAlias)) return null;
              return <ModelSettingsForm
                key={`${found.endpointId}:${found.model.modelId}`}
                endpointId={found.endpointId} model={found.model}
                onSave={onSave}
                onSaveReady={(save) => modelSettings.register({endpointId: found.endpointId, gatewayAlias: found.model.gatewayAlias}, save)}
                onLoad={onLoad}
                onUnload={onUnload}
                onLoadProgress={onLoadProgress}
                onLoaded={() => refreshStudioSettings(found.endpointId, found.model)}
                onActiveChange={(active) => onStudioLoadActive(found.model.gatewayAlias, active)}
              />;
            })()}
          </fieldset>
        </div>
        <fieldset className="grid items-start gap-4 border-t border-border-soft pt-4 sm:grid-cols-2 lg:grid-cols-3">
          <legend className="pr-3 text-sm font-semibold text-text">Execution</legend>
          <div data-launch-step="rounds" hidden={Boolean(locked)} className="grid justify-items-start gap-1">
            <label className="grid gap-1 font-mono text-[11px] text-faint">
              Rounds
              <select
                aria-label="Rounds"
                className="input w-20"
                disabled={isSubmitting}
                value={rounds}
                onChange={(event) =>
                  changeIntent(() => setRounds(Number(event.target.value)))
                }
              >
                {Array.from({ length: MAX_ROUNDS }, (_unused, index) => index + 1).map(
                  (round) => (
                    <option key={round} value={round}>
                      {round}
                    </option>
                  ),
                )}
              </select>
            </label>
            <span className="font-mono text-[11px] text-muted">
              {rounds} {rounds === 1 ? "round enables" : "rounds enable"} pass@{rounds}
            </span>
            <span className="font-mono text-[11px] text-muted">
              {plannedTrials} planned trials
            </span>
          </div>
          <label className="grid gap-1 font-mono text-[11px] text-faint">
            Max concurrent trials
            <input
              type="number"
              min={1}
              step={1}
              value={maxConcurrency}
              placeholder="Uncapped"
              disabled={isSubmitting}
              className="input w-56"
              aria-label="Max concurrent trials"
              onChange={(event) =>
                changeIntent(() => setMaxConcurrencyInput(event.target.value))
              }
            />
            {maxConcurrencyRefusal ? (
              <span role="alert">{maxConcurrencyRefusal}</span>
            ) : null}
            <span>
              {hasSubscriptionTarget
                ? "A subscription credential shares one account's rate limit across every concurrent trial; cap it to avoid self-inflicted 429s."
                : "Leave blank to start every trial at once."}
            </span>
            {launchRuns > 1 ? (
              <span>{`The cap is shared across the ${launchRuns} ${teamLaunches.length ? "run groups" : "compared versions"}.`}</span>
            ) : null}
          </label>
          <div
            data-launch-step="automatic-retries"
            className="grid justify-items-start gap-1"
          >
            <label className="grid gap-1 font-mono text-[11px] text-faint">
              Automatic retries
              <select
                aria-label="Automatic retries"
                className="input w-20"
                disabled={isSubmitting}
                value={automaticRetries}
                onChange={(event) =>
                  changeIntent(() =>
                    setAutomaticRetries(Number(event.target.value)),
                  )
                }
              >
                {Array.from(
                  { length: MAX_AUTOMATIC_RETRIES + 1 },
                  (_unused, index) => index,
                ).map((retries) => (
                  <option key={retries} value={retries}>
                    {retries}
                  </option>
                ))}
              </select>
            </label>
            <span className="font-mono text-[11px] text-muted">
              {automaticRetries === 0
                ? "never retries a rate-limited or transient system failure"
                : `retries a rate-limited or transient system failure up to ${automaticRetries} ${automaticRetries === 1 ? "time" : "times"}`}
            </span>
          </div>
          {hasTeams ? <div className="sm:col-span-2 lg:col-span-3"><TeamNames lineup={lineup} disabled={isSubmitting} /></div> : null}
          {hasSingles && !campaign && !promptArms && source.kind !== "dataset" && !skillOverlay.overlayId ? (
            <label className="text-xs sm:col-span-2 lg:col-span-3">
              <input type="checkbox" checked={useActiveSkill} disabled={isSubmitting} onChange={(event) => changeIntent(() => setUseActiveSkill(event.target.checked))} />{" "}
              Use my active skill revision for this benchmark (otherwise use image skills)
            </label>
          ) : null}
          {campaign || !hasSingles ? null : promptArms ? (
            <p className="font-mono text-[11px] text-muted sm:col-span-2 lg:col-span-3">
              Runs each version twice, as Committed prompts and Edited prompts, linked
              for comparison.
            </p>
          ) : (
            <SkillOverlayStep
              devUserId={devUserId}
              overlayId={skillOverlay.overlayId}
              compare={skillOverlay.compare}
              canCompare={comparedVersions <= 1}
              disabled={isSubmitting}
              onChange={(next) => changeIntent(() => {
                setSkillOverlay(next);
                setUseActiveSkill(false);
              })}
            />
          )}
          <div data-launch-step="run-on" hidden={Boolean(locked)} className="sm:col-span-2 lg:col-span-3">
            <fieldset
              className="flex flex-wrap items-center gap-3 font-mono text-[11px] text-muted"
              aria-label="Run on"
              disabled={isSubmitting}
            >
              <legend className="text-faint">Run on</legend>
              {laneReadiness.isPending ? (
                <span className="text-faint">checking…</span>
              ) : null}
              {lanes.map((lane) => (
                <label key={lane.provider} className="flex items-center gap-1.5">
                  <input
                    type="radio"
                    name="benchmark-run-lane"
                    checked={runLane === lane.provider}
                    disabled={hasTeams && !lineup.fitsLane(lane)}
                    aria-describedby={`benchmark-run-lane-${lane.provider}-state`}
                    onChange={() =>
                      changeIntent(() => setRunLane(lane.provider))
                    }
                  />
                  {lane.label}
                  <span
                    id={`benchmark-run-lane-${lane.provider}-state`}
                    aria-hidden="true"
                    className={lane.ready && !(hasTeams && !lineup.fitsLane(lane)) ? "text-ok" : "text-warn"}
                  >
                    {hasTeams && !lineup.fitsLane(lane) ? "does not run teams" : lane.ready ? "ready" : lane.canPrepare ? "prepares automatically" : "unavailable"}
                  </span>
                </label>
              ))}
              {selectedLaneStatus?.takesProvisioningModel && !campaign ? (
                <label className="flex items-center gap-1.5">
                  VM provisioning
                  <select
                    aria-label="VM provisioning"
                    className="input w-28"
                    value={provisioning}
                    onChange={(event) => changeIntent(() => setProvisioning(event.target.value))}
                  >
                    <option value="">Default</option>
                    <option value="STANDARD">Standard</option>
                    <option value="SPOT">Spot</option>
                  </select>
                </label>
              ) : null}
          </fieldset>
        </div>
        </fieldset>
        <div data-launch-step="launch" className="justify-self-start border-t border-border-soft pt-4">
          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="button"
              onClick={() => void launch()}
              disabled={
                isSubmitting ||
                Boolean(refusal) ||
                Boolean(laneRefusal) ||
                Boolean(maxConcurrencyRefusal) ||
                selectedCount === 0
              }
            >
              {isSubmitting
                ? "Launching…"
                : error
                  ? "Retry launch"
                  : loadNoticeText
                    ? "Load and run"
                    : (campaign?.action ?? "Launch run group")}
            </Button>
            {campaign?.beside}
          </div>
          {campaign?.notice ? (
            <p className="mt-2 max-w-xl font-mono text-[11px] text-muted">{campaign.notice}</p>
          ) : null}
        </div>
      </div>
      <div className="mb-3">
        <LaneReadinessRecheck
          disabled={laneReadiness.isFetching || isSubmitting}
          onRecheck={/** Fetch current lane verdicts while leaving the benchmark setup open. */ () => void laneReadiness.refetch()}
        />
      </div>

      {laneRefusal ? <p className="mb-2 font-mono text-[11px] text-warn">{laneRefusal}</p> : null}

      {!refusal && loadNoticeText ? (
        <p className="mb-2 font-mono text-[11px] text-warn">{loadNoticeText}</p>
      ) : null}

      {refusal || selectedCount === 0 ? (
        <p className="mb-2 font-mono text-[11px] text-warn">
          {selectedCount === 0
            ? "Select at least one task."
            : refusal}
        </p>
      ) : null}
      {error && refusedVersionIndex < 0 ? (
        <p role="alert" className="mb-2 whitespace-pre-line font-mono text-[11px] text-err">
          <CreditRefusalText text={error.message} />
        </p>
      ) : null}
      {launched.length > 0 ? (
        <div role="status" className="mb-2 flex flex-wrap items-center gap-3 font-mono text-[11px] text-ok">
          <span>
            {launchNotice ??
              `Run group ${launched.join(", ")} submitted. Trials start as capacity becomes available.`}
          </span>
          {launched.map((groupId) => (
            <Link
              key={groupId}
              href={`${sourceHref(source)}?view=runs&group=${groupId}`}
              className="underline"
            >
              {launched.length > 1 ? `Open run group ${groupId.slice(0, 8)}` : "Open run group"}
            </Link>
          ))}
          <Link href={`${sourceHref(source)}?view=runs`} className="underline">
            View runs
          </Link>
        </div>
      ) : null}
    </section>
  );
}
