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
import { ApiRequestError, fetchEndpoint, HarnessVersionRequestError, type CredentialModelListing } from "@/data/client";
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

import { SkillOverlayStep } from "./skill-overlay-step";

const MAX_ROUNDS = 8;
const MAX_AUTOMATIC_RETRIES = 8;
const TASK_PAGE_SIZE = 500;
export const MAX_SUBSET_TASKS = 500;

type TaskSelectionMode = "all" | "subset";
/** A lane provider from the server registry; the radios render whatever it lists. */
type RunLane = string;

interface SupersededStudioRefresh {
  readonly endpointId: string;
  readonly modelId: string;
  readonly previousAliases: Set<string>;
}

interface FailedStudioRefresh {
  readonly endpointId: string;
  readonly modelId: string;
  readonly previousAliases: Set<string>;
  readonly error: unknown;
}

interface PendingStudioRefresh {
  readonly endpointId: string;
  readonly modelId: string;
  readonly gatewayAlias: string;
  readonly promise: Promise<void>;
}

interface StudioSave {
  rekeyed: boolean;
  readonly verifiedModels: Set<string>;
  readonly superseded: Map<string, SupersededStudioRefresh>;
  readonly failedRefreshes: Map<string, FailedStudioRefresh>;
  readonly endpoints: Map<string, ModelEndpoint>;
}

/** Record a stale refresh on *save* so a joined launch re-verifies against its own model snapshot. */
function recordSupersededRefresh(
  save: StudioSave | null,
  endpointId: string,
  selectedModel: EndpointModel,
) {
  if (!save) return;
  const key = `${endpointId}:${selectedModel.modelId}`;
  const entry = save.superseded.get(key)
    ?? { endpointId, modelId: selectedModel.modelId, previousAliases: new Set<string>() };
  entry.previousAliases.add(selectedModel.gatewayAlias);
  save.superseded.set(key, entry);
}

/** Record a same-selection refresh failure on *save* so a joined launch cannot ignore it. */
function recordFailedRefresh(
  save: StudioSave | null,
  endpointId: string,
  selectedModel: EndpointModel,
  error: unknown,
) {
  if (!save) return;
  const key = `${endpointId}:${selectedModel.modelId}`;
  const previousAliases = save.failedRefreshes.get(key)?.previousAliases ?? new Set<string>();
  previousAliases.add(selectedModel.gatewayAlias);
  save.failedRefreshes.set(key, { endpointId, modelId: selectedModel.modelId, previousAliases, error });
}

interface PendingLaunch {
  readonly key: string;
  readonly fingerprint: string;
  readonly savedAt: number;
}

/** A reload after a lost response picks the launch up; a later launch is a new one. */
const PENDING_LAUNCH_TTL_MS = 15 * 60 * 1000;

/** FNV-1a over the request fingerprint: a short, stable storage-slot suffix. */
function fingerprintHash(fingerprint: string): string {
  let hash = 0x811c9dc5;
  for (let index = 0; index < fingerprint.length; index += 1) {
    hash = Math.imul(hash ^ fingerprint.charCodeAt(index), 0x01000193);
  }
  return (hash >>> 0).toString(16);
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
  const judge = useJudgeSetup(devUserId);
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
    const resolved = withRosterCredentials(roster, rawTargets);
    return locked
      ? resolved.map((target) => lockedTarget(target, locked, cardRow(roster, target)))
      : resolved;
  }, [roster, rawTargets, locked]);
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
  // 194: default budget is 1 automatic retry, matching the server default.
  const [automaticRetries, setAutomaticRetries] = useState(draft?.automaticRetries ?? 1);
  const [runLane, setRunLane] = useState<RunLane | null>(locked?.lane ?? draft?.runLane ?? null);
  const [isSubmitting, setIsSubmitting] = useState(false);
  // A launch captures the selection it was given; the owning page holds it until done.
  useEffect(() => {
    onLaunchingChange?.(isSubmitting);
  }, [isSubmitting, onLaunchingChange]);
  // An unmounted launcher can no longer report its outcome, so it releases the lock.
  useEffect(() => () => onLaunchingChange?.(false), [onLaunchingChange]);
  const [error, setError] = useState<Error | null>(null);
  const [launched, setLaunched] = useState<string | null>(null);
  const [launchNotice, setLaunchNotice] = useState<string | null>(null);
  // The key of the last unsettled launch, reused only for that exact request.
  const idempotencyKey = useRef<{ key: string; fingerprint: string } | null>(null);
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
    [...targets.map((target) => target.providerModelId), judge.judgeModel],
    `${devUserId}:${controlledSelectionKey}`,
  );
  const endpoints = studioAliasHandoff.endpoints;
  const studioJudgeModels = useStudioModelBindings(endpoints, [judge.judgeModel], `${devUserId}:${controlledSelectionKey}`);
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
  const plannedTrials = selectedCount * targets.length * rounds;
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
  // A pick that turns runnable again can take a page's subset past the cap.
  const overCap =
    taskSelection?.mode === "subset" && taskSelection.taskIds.length > MAX_SUBSET_TASKS
      ? `Over the ${MAX_SUBSET_TASKS}-task subset limit: remove ${
          taskSelection.taskIds.length - MAX_SUBSET_TASKS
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
    (promptArms?.qaProposalId && comparedVersions > 1
      ? "Task QA comparisons require exactly one target version. Remove extra versions to launch the committed and edited arms."
      : null) ??
    armsOverCap ??
    pickedRowRefusal(targets, agents.rows, agents.rowErrors) ??
    siblingDuplicateRefusal(roster, targets) ??
    (chosenTargets.length === 0 ? [chosenTargets] : siblingRunGroups(chosenTargets))
      .map((group) =>
        resolveRunTargetRefusal(roster, group, confirmedDelisted, credentialSnapshot),
      )
      .find(Boolean) ??
    // Raw (possibly-undefined) resource, not the `[]` fallback below: the
    // gate must distinguish "still loading" from "resolved, none registered".
    credentialListingRefusal(roster, targets, credentialListings) ??
    studioLoadRefusal(roster, targets, vault.resources.endpoints ? endpoints : undefined, activeStudioLoads) ??
    samplingPendingRefusal(targets, pendingSampling) ??
    judge.judgeCatalogRefusal ??
    // Review findings shown invalid: a loaded catalog is never empty (see the seeding effect below), so that
    // effect always runs and this wait ends; the text is the refusal that shipped in cd298abb1e, so the
    // in-app guide gains no new check.
    (judgeRestored ? null : "Wait for the judge catalog to load.") ??
    judgeConfigurationRefusal(
      judge.judgeSources,
      judge.judgeBackend,
      judge.judgeModel,
      judge.judgeEffort,
      judge.judgeCredentialId,
    ) ??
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
    loadNotices.length > 0 ? loadNotices.map(studioLoadNoticeText).join(" ") : null;
  const lanes = laneReadiness.data?.lanes ?? [];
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
      : maxConcurrency && comparedRuns > 1 && Number(maxConcurrency) < comparedRuns
        ? `A cap of ${maxConcurrency} cannot be shared across the ${comparedRuns} compared versions; raise it.`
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
      skillOverlay, automaticRetries, runLane,
      judge: judgeRestored || !keptJudge
        ? { backend: judgeBackend, model: judgeModel, effort: judgeEffort, credentialId: judgeCredentialId }
        : keptJudge,
    });
  }, [locked, draftSlot, rawTargets, rounds, maxConcurrencyInput, useActiveSkill, skillOverlay,
    automaticRetries, runLane, judgeRestored, keptJudge, judgeBackend, judgeModel, judgeEffort, judgeCredentialId]);

  useEffect(() => {
    if (previousControlledSelectionKey.current === controlledSelectionKey) {
      return;
    }
    previousControlledSelectionKey.current = controlledSelectionKey;
    idempotencyKey.current = null;
    setError(null);
    setLaunched(null);
    setLaunchNotice(null);
  }, [controlledSelectionKey]);

  // This event helper invokes the callback directly; it is not a React state updater.
  function changeIntent(change: () => void) {
    idempotencyKey.current = null;
    setError(null);
    setLaunched(null);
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

  /** Reuse the awaited endpoint list for the REST fallback when its query is active. */
  function freshRestEndpoints() {
    const query = queryClient.getQueryCache().find<readonly ModelEndpoint[]>({
      queryKey: queryKeys.endpoints(devUserId),
      exact: true,
    });
    return query?.isActive()
      && query.state.status === "success"
      && query.state.fetchStatus === "idle"
      && !query.state.isInvalidated
      && query.state.data
      ? studioAliasHandoff.reconcile(query.state.data)
      : undefined;
  }

  /** Apply one verified owner-detail snapshot to handoff state, launch tracking, and selected aliases. */
  function applyEndpointDetail(
    current: ModelEndpoint,
    save: StudioSave | null,
    modelsToReconcile: readonly {
      readonly modelId: string;
      readonly liveModel?: EndpointModel;
      readonly extraPreviousAliases: readonly string[];
      readonly requirePresent?: boolean;
    }[],
  ) {
    if (current.revokedAt) throw new Error("The Studio endpoint was revoked.");
    if (save) save.endpoints.set(current.id, current);
    const previous = endpoints.find(/** Match this endpoint in the current render snapshot. */ (endpoint) => endpoint.id === current.id);
    const aliases = new Map<string, string>();
    for (const model of previous?.models ?? []) {
      const next = current.models.find(/** Match model in fresh owner detail. */ (candidate) => candidate.modelId === model.modelId);
      if (next && next.gatewayAlias !== model.gatewayAlias) aliases.set(model.gatewayAlias, next.gatewayAlias);
    }
    for (const { modelId, liveModel, extraPreviousAliases, requirePresent } of modelsToReconcile) {
      const next = current.models.find(/** Match reconciled model in fresh owner detail. */ (candidate) => candidate.modelId === modelId);
      if (!next && requirePresent) {
        throw new Error("The Studio model is no longer available on this endpoint. Review the selection and retry launch.");
      }
      if (save) save.verifiedModels.add(`${current.id}:${modelId}`);
      if (liveModel) studioAliasHandoff.remember(current, liveModel);
      if (!next) continue;
      const previousAliases = liveModel ? [liveModel.gatewayAlias, ...extraPreviousAliases] : extraPreviousAliases;
      for (const previousAlias of previousAliases) {
        if (previousAlias !== next.gatewayAlias) aliases.set(previousAlias, next.gatewayAlias);
      }
    }
    if (!aliases.size) return;
    // The user can choose a different judge while a manual save awaits detail.
    const { targets: currentTargets, judgeModel } = currentStudioPicks.current;
    const judgeAlias = aliases.get(judgeModel);
    if (save && (judgeAlias
      || currentTargets.some((target) => target.providerModelId && aliases.has(target.providerModelId)))) {
      save.rekeyed = true;
    }
    setTargets((previousTargets) => previousTargets.map((target) => {
      const alias = target.providerModelId && aliases.get(target.providerModelId);
      if (!alias) return target;
      return {...target, providerModelId: alias};
    }));
    if (judgeAlias) judge.pickJudgeModel(judgeAlias);
  }

  /** Reconcile the model's new alias before a settings save can release a launch. */
  async function refreshStudioSettings(endpointId: string, selectedModel: EndpointModel) {
    /** Run one owner-detail read and reconcile it when still on the originating selection. */
    const execute = async () => {
      const previous = endpoints.find((endpoint) => endpoint.id === endpointId);
      if (!previous) return;
      /** True when the launcher unmounted or switched away from this save's controlled selection. */
      const staleForSelection = () => !mounted.current || currentSelectionKey.current !== controlledSelectionKey;
      // Zero can still have the old display when the load finishes.
      let current: ModelEndpoint;
      try {
        current = freshRestEndpoints()?.find((endpoint) => endpoint.id === endpointId)
          ?? await fetchEndpoint(endpointId);
      } catch (detailError) {
        if (staleForSelection()) {
          recordSupersededRefresh(studioSave.current, endpointId, selectedModel);
          return;
        }
        recordFailedRefresh(studioSave.current, endpointId, selectedModel, detailError);
        throw detailError;
      }
      if (staleForSelection()) {
        recordSupersededRefresh(studioSave.current, endpointId, selectedModel);
        return;
      }
      try {
        applyEndpointDetail(current, studioSave.current, [{
          modelId: selectedModel.modelId,
          liveModel: selectedModel,
          extraPreviousAliases: [],
          requirePresent: Boolean(studioSave.current),
        }]);
      } catch (applyError) {
        recordFailedRefresh(studioSave.current, endpointId, selectedModel, applyError);
        throw applyError;
      }
    };
    const tracked = execute().finally(/** Remove this pending refresh before any launch waiter resumes. */ () => {
      pendingStudioRefreshes.current.delete(pending);
    });
    const pending: PendingStudioRefresh = {
      endpointId,
      modelId: selectedModel.modelId,
      gatewayAlias: selectedModel.gatewayAlias,
      promise: tracked,
    };
    pendingStudioRefreshes.current.add(pending);
    await tracked;
  }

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
      ...(maxConcurrency
        ? { maxConcurrency: Number(maxConcurrency) }
        : {}),
      ...(configured.compaction ? { compaction: configured.compaction } : {}),
      ...(Object.keys(harnessVersionsFor(roster, group)).length > 0
        ? { harnessVersions: harnessVersionsFor(roster, group) }
        : {}),
      automaticRetryMaxRetries: automaticRetries,
      sandbox: runLane,
    });
    const chosen =
      taskSelection ??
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
    // Review note (PR 1368): `origin` stays out on purpose. A retry after a lost response must
    // replay the runs it may have started, which did test that change; a new key pays twice.
    const fingerprint = JSON.stringify({ selection, requests, campaign: campaign?.intent });
    // One slot per exact request, so another launch or tab never touches this one.
    const pendingSlot = `ge.pending-launch:${devUserId}:${sourceKey(source)}:${fingerprintHash(fingerprint)}`;
    // A launch whose response was lost, even across a reload, replays under its key.
    const decideKey = () => {
      const pending = readPendingLaunch(pendingSlot);
      const inPage =
        idempotencyKey.current?.fingerprint === fingerprint
          ? idempotencyKey.current.key
          : null;
      const decided =
        pending?.fingerprint === fingerprint ? pending.key : (inPage ?? crypto.randomUUID());
      idempotencyKey.current = { key: decided, fingerprint };
      writePendingLaunch(pendingSlot, { key: decided, fingerprint, savedAt: Date.now() });
      return decided;
    };
    setHeld({ count: selectedCount, key: controlledSelectionKey });
    setIsSubmitting(true);
    setError(null);
    let created: readonly RunGroup[] = [];
    const save: StudioSave = {
      rekeyed: false,
      verifiedModels: new Set(),
      superseded: new Map(),
      failedRefreshes: new Map(),
      endpoints: new Map(),
    };
    studioSave.current = save;
    try {
      const launchAliasGroups = groups.map((group) => [
        ...group.flatMap((target) => target.providerModelId ? [target.providerModelId] : []),
        ...(judge.judgeBackend && judge.judgeModel ? [judge.judgeModel] : []),
      ]);
      const launchAliases = new Set(launchAliasGroups.flat());
      const launchModelKeys = new Set<string>();
      const currentRestEndpoints = freshRestEndpoints();
      const endpointSnapshots = currentRestEndpoints ? [endpoints, currentRestEndpoints] : [endpoints];
      for (const alias of launchAliases) {
        for (const snapshot of endpointSnapshots) {
          const match = findStudioLoadModel(snapshot, alias);
          if (match) launchModelKeys.add(`${match.endpointId}:${match.model.modelId}`);
        }
      }
      /** True when a Studio refresh entry targets a model used by this launch. */
      const usesLaunchStudioModel = (
        endpointId: string,
        modelId: string,
        aliases: Iterable<string>,
      ): boolean => {
        if (launchModelKeys.has(`${endpointId}:${modelId}`)) return true;
        for (const alias of aliases) {
          if (launchAliases.has(alias)) return true;
        }
        return false;
      };
      await modelSettings.save(launchAliasGroups);
      for (;;) {
        const matching = [...pendingStudioRefreshes.current].filter(
          /** Keep only pending refreshes for Studio models used by this launch. */
          (entry) => usesLaunchStudioModel(entry.endpointId, entry.modelId, [entry.gatewayAlias]),
        );
        if (matching.length === 0) break;
        await Promise.all(matching.map(/** Propagate any rejection from a matching pending refresh. */ (entry) => entry.promise));
      }
      if (stale()) return;
      for (const [key, failure] of save.failedRefreshes) {
        if (save.verifiedModels.has(key)) continue;
        if (usesLaunchStudioModel(failure.endpointId, failure.modelId, failure.previousAliases)) {
          throw failure.error;
        }
      }
      const pendingByEndpoint = new Map<string, SupersededStudioRefresh[]>();
      for (const [key, entry] of save.superseded) {
        if (save.verifiedModels.has(key)) continue;
        if (!usesLaunchStudioModel(entry.endpointId, entry.modelId, entry.previousAliases)) continue;
        const list = pendingByEndpoint.get(entry.endpointId) ?? [];
        list.push(entry);
        pendingByEndpoint.set(entry.endpointId, list);
      }
      if (pendingByEndpoint.size > 0) {
        const fetchedEndpoints = await Promise.all(
          [...pendingByEndpoint.entries()].map(
            /** Fetch fresh owner detail for each superseded endpoint concurrently. */
            async ([endpointId, entries]) => ({
              endpointId,
              entries,
              current: await fetchEndpoint(endpointId),
            }),
          ),
        );
        if (stale()) return;
        for (const { endpointId, entries, current } of fetchedEndpoints) {
          const liveEndpoint = endpoints.find(/** Match this endpoint in the current render snapshot. */ (endpoint) => endpoint.id === endpointId);
          applyEndpointDetail(current, save, entries.map(/** Pair each superseded model with its current live snapshot if still present. */ (entry) => ({
            modelId: entry.modelId,
            liveModel: liveEndpoint?.models.find(/** Match the model in the live snapshot. */ (model) => model.modelId === entry.modelId),
            extraPreviousAliases: [...entry.previousAliases],
            requirePresent: true,
          })));
        }
      }
      if (stale()) return;
      if (save.rekeyed) throw new Error("Model variant updated. Review the refreshed selection and retry launch.");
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
      // Another tab deciding the same request waits here, then reuses this key.
      const key =
        typeof navigator !== "undefined" && navigator.locks
          ? await navigator.locks.request(pendingSlot, async () => decideKey())
          : decideKey();
      if (campaign) {
        const run = requests[0]!;
        await campaign.submit(run, key);
        writePendingLaunch(pendingSlot, null);
        if (!stale()) idempotencyKey.current = null;
        return;
      }
      created =
        requests.length > 1
          ? (
              await submitComparison({
                source,
                selection,
                idempotencyKey: key,
                runs: requests,
                qaProposalId: promptArms?.qaProposalId,
                // Verdicts read every run against the first, so only one pair tests the origin.
                origin: requests.length === 2 ? promptArms?.origin : undefined,
              })
            ).groups
          : [
              await submitRunGroup({
                source,
                selection,
                idempotencyKey: key,
                run: requests[0]!,
              }),
            ];
      writePendingLaunch(pendingSlot, null);
      if (stale()) return;
      idempotencyKey.current = null;
      for (const group of created) {
        queryClient.setQueryData(["run-group", devUserId, group.groupId], group);
      }
      setLaunched(created[0]!.groupId);
      onLaunched?.(created);
      setLaunchNotice(
        created.length > 1
          ? `Submitted ${created.length} linked run groups to compare ${promptArms ? "committed prompts with edited prompts" : comparesSkills ? "the image's skills with the uploaded ones" : "harness versions"}. Trials start as capacity becomes available.`
          : null,
      );
    } catch (cause) {
      // Only an API refusal proves nothing launched; otherwise the key waits for a retry.
      if (cause instanceof ApiRequestError && cause.status < 500) {
        writePendingLaunch(pendingSlot, null);
      }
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
          <fieldset className="min-w-0 grid gap-3">
            <legend className="mb-3 text-sm font-semibold text-text">Agent</legend>
            <AgentSelector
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
            />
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
            />

            {(() => {
              const onSave = vault.actions["endpoints.setSampling"];
              const onLoad = vault.actions["endpoints.load"];
              const onUnload = vault.actions["endpoints.unload"];
              const onLoadProgress = vault.actions["endpoints.loadProgress"];
              if (!onSave || !onLoad || !onUnload || !onLoadProgress) return null;
              const found = studioJudgeModels.get(judge.judgeModel);
              if (!judge.judgeBackend || !found || targets.some((target) =>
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
            {comparedRuns > 1 ? (
              <span>{`The cap is shared across the ${comparedRuns} compared versions.`}</span>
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
          {!campaign && !promptArms && source.kind !== "dataset" && !skillOverlay.overlayId ? (
            <label className="text-xs sm:col-span-2 lg:col-span-3">
              <input type="checkbox" checked={useActiveSkill} disabled={isSubmitting} onChange={(event) => changeIntent(() => setUseActiveSkill(event.target.checked))} />{" "}
              Use my active skill revision for this benchmark (otherwise use image skills)
            </label>
          ) : null}
          {campaign ? null : promptArms ? (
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
                    aria-describedby={`benchmark-run-lane-${lane.provider}-state`}
                    onChange={() =>
                      changeIntent(() => setRunLane(lane.provider))
                    }
                  />
                  {lane.label}
                  <span
                    id={`benchmark-run-lane-${lane.provider}-state`}
                    aria-hidden="true"
                    className={lane.ready ? "text-ok" : "text-warn"}
                  >
                    {lane.ready ? "ready" : lane.canPrepare ? "prepares automatically" : "unavailable"}
                  </span>
                </label>
              ))}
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
        <p role="alert" className="mb-2 font-mono text-[11px] text-err">
          {error.message}
        </p>
      ) : null}
      {launched ? (
        <div role="status" className="mb-2 flex flex-wrap items-center gap-3 font-mono text-[11px] text-ok">
          <span>
            {launchNotice ??
              `Run group ${launched} submitted. Trials start as capacity becomes available.`}
          </span>
          <Link
            href={`${sourceHref(source)}?view=runs&group=${launched}`}
            className="underline"
          >
            Open run group
          </Link>
          <Link href={`${sourceHref(source)}?view=runs`} className="underline">
            View runs
          </Link>
        </div>
      ) : null}
    </section>
  );
}
