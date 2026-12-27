"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Activity, type ReactNode, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";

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
} from "@/app/(app)/runs/studio-launch-verification";
import { Button, buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import type { Credential, CredentialOption, CredentialProvider, EndpointModel, ModelEndpoint, RunTargetSelection, VerifierModes } from "@/contracts";
import { fetchEndpoint } from "@/data/client";
import { queryKeys, useVault } from "@/data/hooks";
import { providerLabel } from "@/lib/credential-catalog";
import { seatEffortLabel } from "@/lib/effort-label";
import {
  samplingPendingRefusal,
  STUDIO_RELOAD_REFUSAL,
  studioLoadNotices,
  studioLoadNoticeText,
  studioLoadRefusal,
  withSamplingPending,
} from "@/lib/harness-routing";
import { EFFORT_OPTION, unsetOptionWords } from "@/lib/launch-options";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { cardRow } from "@/lib/harness-versions";
import { editedChoices, judgeNames, startShChoices, startShJudge, startShRefusal, startShUnsetTaskDefault } from "@/lib/start-sh-picks";
import { configurationModelLabel, findSelfHostedModel, isSelfHostedAlias, selfHostedSourceLabel } from "@/lib/self-hosted";
import { useModelSettings } from "@/lib/use-model-settings";
import { useStudioAliasHandoff } from "@/lib/use-studio-alias-handoff";
import { useStudioModelBindings } from "@/lib/use-studio-model-bindings";
import { preview, wireLineup, type TeamRequest, type Seat, type Choices, type SeatPick, type SeatKey } from "@/data/team-plans-client";
import { judgeConfigurationRefusal, judgeSelectionEnvironment } from "@/data/run-setup";
import { JudgeControls, NO_MODEL_REFUSAL, useJudgeSetup, useTargetPick } from "./run-setup";
import { StartShSetup, usePackageDrafts, usePackageSetups, type Panel, type StartSh } from "./start-sh-setup";
import { ownKeyRoute, routeLacksModelRefusal } from "./target-refusal";
import { collectTeamModelSettings, TeamModelSettingsPanel } from "./team-model-settings";
import { TeamSeatPicker } from "./team-seat-picker";
import { TeamLaunch, type TeamJob } from "./team-launch";
import type { BenchmarkSource, SubmitRunGroupInput } from "@/data/run-groups-client";

type Version = { id: string; title: string; version: number | string; tags?: readonly string[]; contributorId?: string; verifierModes?: VerifierModes | null };
/** Run setup's refusal of each picked seat, keyed by the pick as JSON. */
type Refusals = Readonly<Record<string, string>>;
type StudioStatus = { readonly refusal: string | null; readonly notices: readonly string[] };
const EMPTY_STUDIO_STATUS: StudioStatus = { refusal: null, notices: [] };
const input = "min-w-0 rounded border border-border bg-elev px-2 py-1 text-xs text-text";
const caption = "font-mono text-[11px] text-muted";
/** A seat is judged from its roster row alone, so the planner passes no key's own list.
 *  Run setup, which also reads the key's live list, can refuse more. */
const NO_KEY_LISTS = new Map<string, never>();

/** Avoid any extra requests for ordinary tasks. The tag is a discovery hint only. */
export function TeamSetup({ tasks, devUserId, children, source, job, onLaunchingChange, startSh, taskSelection, selectedCount }: {
  taskSelection?: SubmitRunGroupInput["selection"]; selectedCount?: number;
  tasks: readonly Version[]; devUserId: string; children: ReactNode; source?: BenchmarkSource; job?: TeamJob;
  onLaunchingChange?: (launching: boolean) => void;
  /** The one task's own start.sh is what runs: its form takes the place of rounds, concurrency and the preview. */
  startSh?: StartSh;
}) {
  const teams = tasks.filter((task) => task.tags?.includes("team-harness"));
  const scope = JSON.stringify([devUserId, source]);
  const packageDrafts = usePackageDrafts(scope, teams);
  const [routes, setRoutes] = useState({ scope, ordinary: [] as string[] });
  const ordinary = routes.scope === scope ? routes.ordinary.filter((id) => teams.some((team) => team.id === id)) : [];
  if (routes.scope !== scope || routes.ordinary.length !== ordinary.length) setRoutes({ scope, ordinary });
  if (!teams.length && job) return <Standalone key={scope + tasks[0].id} version={tasks[0]} user={devUserId} job={job}>{children}</Standalone>;
  if (!teams.length) return <Ordinary user={devUserId} startSh={startSh}>{children}</Ordinary>;
  return <Planner key={JSON.stringify([scope, taskSelection?.mode, tasks.map((task) => task.id).sort(), teams.map((task) => task.id).sort()])}
    versions={teams} user={devUserId} selection={selectedCount ?? tasks.length} taskSelection={taskSelection}
    packageDrafts={packageDrafts} ordinary={ordinary} toggle={(id) => setRoutes({ scope, ordinary: ordinary.includes(id)
      ? ordinary.filter((other) => id !== other) : [...ordinary, id] })} source={source} job={job} onLaunchingChange={onLaunchingChange}
    startSh={startSh}>{children}</Planner>;
}

type Judge = ReturnType<typeof useJudgeSetup>;
type StartShMode = { offer: StartSh["offer"]; siteGrades: boolean };

/** Whether the site grades *startSh* given the raw judge selection's supplied names. */
function resolvedSiteGrades(startSh: StartSh, judge: Judge): boolean {
  const hidden = judgeNames(judge.judgeSources, startSh.offer);
  const env = judge.judgeBackend
    ? judgeSelectionEnvironment(judge.judgeSources, judge.judgeBackend, judge.judgeModel, judge.judgeEffort, "")
    : undefined;
  if (!env) return startSh.siteGradesFor(hidden);
  const login = (startSh.offer.judge_logins ?? []).find((item) => item.credential_id === judge.judgeCredentialId);
  const prefix = startSh.offer.judge_env_prefix ?? "";
  const loginNames = Object.keys(login?.env ?? {});
  const supplied = new Set([
    ...Object.keys(env),
    ...loginNames,
    ...(prefix ? loginNames.map((name) => name.startsWith(prefix) ? name.slice(prefix.length) : name) : []),
  ]);
  return startSh.siteGradesFor(hidden, supplied);
}

/** The names a judge picker sends, and why its pick holds Start. */
function judgeRequest(judge: Judge, startSh?: StartShMode) {
  const { judgeCredentialId } = judge;
  const args = [judge.judgeSources, judge.judgeBackend, judge.judgeModel, judge.judgeEffort] as const;
  // A judge the script grades with runs on the package's own login when none is picked, so none is asked for.
  const login = judgeCredentialId || (startSh && !startSh.siteGrades ? "own" : "");
  return {
    refusal: judge.judgeBackend ? judge.judgeCatalogRefusal ?? judgeConfigurationRefusal(...args, login) : null,
    // Only our gateway takes the prefix a picked key adds, so a start.sh judge names its provider's own route. Where
    // the site grades, the launch adds that prefix itself.
    env: judgeSelectionEnvironment(...args, startSh ? "" : judgeCredentialId),
  };
}

/** What the judge picker fills of a start.sh run: the ordinary fields where the site grades, else the script's names. */
function judgePanel(judge: Judge, startSh: StartShMode): Panel {
  const { env, refusal } = judgeRequest(judge, startSh);
  const names = judgeNames(judge.judgeSources, startSh.offer);
  const { judgeCredentialId } = judge;
  if (startSh.siteGrades) return { names, refusal, judge: env && { env, judgeCredentialId } };
  return { names, refusal, env: {
    ...Object.fromEntries(Object.entries(env ?? {}).map(([name, value]) => [name, { value }])),
    ...startSh.offer.judge_logins.find((login) => login.credential_id === judgeCredentialId)?.env,
  } };
}

/** Judge picker under its heading (`taskDefault`: script grades; `judgeTaskDefault`: unset falls back to script). */
function Grading({ judge, refusal, taskDefault, judgeTaskDefault }: {
  judge: Judge; refusal: string | null; taskDefault: boolean; judgeTaskDefault?: boolean;
}) {
  return <div className="mb-3 grid min-w-0 gap-2 rounded border border-border p-3">
    <h4 className="text-sm font-semibold">Grading</h4>
    <div className="grid min-w-0 items-end gap-3 @xl:grid-cols-2 @4xl:grid-cols-4 [&_select]:min-w-0 [&_select]:max-w-full">
      <JudgeControls
        {...judge}
        taskDefault={taskDefault}
        judgeTaskDefault={judgeTaskDefault}
        onPickJudgeBackend={judge.pickJudgeBackend}
        onPickJudgeCredential={judge.setJudgeCredentialId}
        onPickJudgeModel={judge.pickJudgeModel}
        onPickJudgeEffort={judge.setJudgeEffort}
        onRetryJudgeCatalog={judge.retryJudgeCatalog}
        onRetryJudgeCredentials={judge.retryJudgeCredentials}
      />
    </div>
    {refusal && <p role="status" className="text-warn">{refusal}</p>}
  </div>;
}

/** A start.sh run with no team panel: its names, under the judge picker where the site grades. */
function StartShAlone({ user, startSh }: { user: string; startSh: StartSh }) {
  const rawJudge = useJudgeSetup(user);
  const mode: StartShMode = { offer: startSh.offer, siteGrades: resolvedSiteGrades(startSh, rawJudge) };
  const judge = startShJudge(rawJudge, mode);
  if (!mode.siteGrades) return startSh.form();
  const panel = judgePanel(judge, mode);
  return <div className="@container min-h-0 min-w-0 flex-1 overflow-auto p-4 text-xs">
    <Grading judge={judge} refusal={panel.refusal} taskDefault={false}
      judgeTaskDefault={startShUnsetTaskDefault(startSh.offer, mode.siteGrades)} />
    {startSh.form(panel)}
  </div>;
}

/** `StartShAlone` from the first time the option is on, hidden while it is off so its judge stays picked. */
function StartShKept({ user, startSh }: { user: string; startSh?: StartSh }) {
  const [last, setLast] = useState(startSh);
  if (startSh && startSh !== last) setLast(startSh);
  return last && <Activity mode={startSh ? "visible" : "hidden"}><StartShAlone user={user} startSh={last} /></Activity>;
}

/** The ordinary launcher, or a start.sh run's names over it while it keeps its state. */
function Ordinary({ user, startSh, children }: { user: string; startSh?: StartSh; children: ReactNode }) {
  return <>
    <StartShKept user={user} startSh={startSh} />
    <Activity mode={startSh ? "hidden" : "visible"}>{children}</Activity>
  </>;
}

/** Preserve manual launch for a package without a readable team workflow. */
function Standalone({ user, version, job, children }: {
  user: string; version: Version; job: TeamJob; children?: ReactNode;
}) {
  const [on, setOn] = useState(false);
  const ordinary = !on && Boolean(children);
  const { onRouteChange } = job;
  useLayoutEffect(() => { onRouteChange?.(ordinary); }, [onRouteChange, ordinary]);
  return <StartShSetup taskId={version.id} contributorId={version.contributorId ?? ""} devUserId={user}
    verifierModes={version.verifierModes} on={on} onToggle={setOn} {...job}>
    {(setup) => <Ordinary user={user} startSh={setup}>{children}</Ordinary>}
  </StartShSetup>;
}

/** Launch the current edits. Only estimates and downloads depend on the last plan read. */
function Planner({ versions, user, children, selection, source, job, onLaunchingChange, startSh: manual, taskSelection, packageDrafts, ordinary, toggle }: {
  packageDrafts: ReturnType<typeof usePackageDrafts>;
  taskSelection?: SubmitRunGroupInput["selection"]; ordinary: string[]; toggle: (id: string) => void;
  versions: Version[]; user: string; children: ReactNode; selection: number; source?: BenchmarkSource; job?: TeamJob;
  onLaunchingChange?: (launching: boolean) => void; startSh?: StartSh;
}) {
  const destination = source ?? job;
  const [original] = useState<TeamRequest>(() => ({
    tasks: Object.fromEntries(versions.map(({ id }) => [id, {}])), rounds: 1, concurrency: 1,
  }));
  const [draft, setDraft] = useState(original);
  const [submitted, setSubmitted] = useState(original);
  const [active, setActive] = useState(versions[0].id);
  const query = (body: TeamRequest) => ({
    queryKey: ["team-plans", user, body],
    queryFn: ({ signal }: { signal: AbortSignal }) => preview(body, signal),
    retry: false, staleTime: Infinity, gcTime: 0,
  });
  const initial = useQuery(query(original));
  const result = useQuery(query(submitted));
  const version = versions[0];
  const plan = initial.data?.tasks[version.id];
  const discovered = destination ? versions.filter(({ id }) => {
    const workflow = initial.data?.tasks[id];
    return workflow && workflow.has_start_sh !== false;
  }) : [];
  const reads = usePackageSetups(user, discovered, packageDrafts, undefined, Boolean(source));
  const enabled = discovered.filter(({ id }) => !ordinary.includes(id));
  const native = enabled.length > 0;
  const setups = new Map(enabled.map(({ id }) => [id, reads[id].setup]));
  if (manual) setups.set(version.id, manual);
  const onRouteChange = job?.onRouteChange;
  useLayoutEffect(() => {
    if (plan) onRouteChange?.(!native);
    else if (!initial.data && !initial.isError) onRouteChange?.(false);
  }, [plan, native, initial.data, initial.isError, onRouteChange]);
  const queryClient = useQueryClient();
  const modelSettings = useModelSettings();
  const rawJudge = useJudgeSetup(user);
  const modes = new Map<string, StartShMode>([...setups].flatMap(([id, setup]) => setup
    ? [[id, { offer: setup.offer, siteGrades: resolvedSiteGrades(setup, rawJudge) }] as const] : []));
  const shared = [...modes.values()];
  const startShMode = shared.find((mode) => !mode.siteGrades) ?? shared[0];
  const judge = startShJudge(rawJudge, startShMode && !startShMode.siteGrades ? {
    siteGrades: false, offer: { ...startShMode.offer, judge_logins: startShMode.offer.judge_logins.filter(({ credential_id }) =>
      shared.every(({ offer }) => offer.judge_logins.some((login) => login.credential_id === credential_id))) },
  } : startShMode);
  const script = native || Boolean(manual);
  const vault = useVault(user, { credentialOptions: true });
  const credentials = vault.resources.credentials;
  const credentialOptions = vault.resources.credentialOptions;
  const rawEndpoints = vault.resources.endpoints;
  const [review, setReview] = useState(0);
  const [rounds, setRounds] = useState("1");
  const [parallel, setParallel] = useState("1");
  const [launchLocked, setLaunchLocked] = useState(false);
  const [activeStudioLoadKeys, setActiveStudioLoadKeys] = useState<ReadonlySet<string>>(() => new Set());
  const [pendingSampling, setPendingSampling] = useState<ReadonlyMap<string, string>>(() => new Map());
  const [studioStatus, setStudioStatus] = useState<StudioStatus>(EMPTY_STUDIO_STATUS);
  const selectionScope = useMemo(
    () => `${user}:${versions.map((task) => task.id).sort().join(",")}`,
    [user, versions],
  );
  const mounted = useRef(true);
  const currentSelectionKey = useRef(selectionScope);
  const currentStudioPicks = useRef({ draft, judgeBackend: judge.judgeBackend, judgeModel: judge.judgeModel });
  const studioSave = useRef<StudioSave | null>(null);
  const pendingStudioRefreshes = useRef(new Set<PendingStudioRefresh>());
  const unverifiedStudioModels = useRef(new Map<string, SupersededStudioRefresh>());
  const unresolvedPrefixEndpoints = useRef(new Map<string, Set<string>>());
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useLayoutEffect(() => {
    currentSelectionKey.current = selectionScope;
    currentStudioPicks.current = { draft, judgeBackend: judge.judgeBackend, judgeModel: judge.judgeModel };
  }, [draft, judge.judgeBackend, judge.judgeModel, selectionScope]);
  const judgeAlias = !script && judge.judgeBackend && judge.judgeModel ? judge.judgeModel : undefined;
  const selectedAliases = useMemo(() => {
    if (script) return [];
    const seatAliases = Object.values(draft.tasks).flatMap((choices) =>
      Object.values(choices.seats ?? {}).flatMap((pick) =>
        "harness" in pick && pick.gateway === "litellm" && !pick.credentialId && pick.providerModelId
          ? [pick.providerModelId]
          : [],
      ),
    );
    return judgeAlias ? [...seatAliases, judgeAlias] : seatAliases;
  }, [draft.tasks, judgeAlias, script]);
  const studioAliasHandoff = useStudioAliasHandoff(rawEndpoints ?? [], selectedAliases, selectionScope);
  const endpoints = rawEndpoints ? studioAliasHandoff.endpoints : undefined;
  const studioBindings = useStudioModelBindings(endpoints, selectedAliases, selectionScope);
  const onStudioLoadActive = useCallback((entryKey: string, activeLoad: boolean) => {
    setActiveStudioLoadKeys((previous) => {
      if (previous.has(entryKey) === activeLoad) return previous;
      const next = new Set(previous);
      if (activeLoad) next.add(entryKey);
      else next.delete(entryKey);
      return next;
    });
  }, []);
  const onModelSamplingPending = useCallback((gatewayAlias: string, pending: boolean, formId: string) => {
    setPendingSampling((previous) => withSamplingPending(previous, formId, gatewayAlias, pending));
  }, []);
  // A sweep or Refresh models is heard with no picker open too: re-read the seats' rows.
  useLiveSubjects([liveSubject.listings(user)], ["agents", user, "models"]);
  // The preview names each seat's key, which a saved key, its default or a model list can change.
  useLiveSubjects([liveSubject.credentials(user), liveSubject.listings(user)], ["team-plans", user]);
  const [refusals, setRefusals] = useState<Refusals>({});
  // A start.sh run shows and sends the draft as it can take it, so switching the option back loses nothing.
  const shown = { ...draft, tasks: Object.fromEntries(Object.entries(draft.tasks).map(([id, seats]) => {
    const setup = setups.get(id);
    return [id, setup ? startShChoices(seats, initial.data?.tasks[id]?.members ?? [], setup.offer, credentials) : seats];
  })) };
  const picks = harnessPicks(shown).filter((pick) => !script || pick.credentialId);
  const modelActions = useMemo(() => ({
    setSampling: vault.actions?.["endpoints.setSampling"],
    load: vault.actions?.["endpoints.load"],
    unload: vault.actions?.["endpoints.unload"],
    loadProgress: vault.actions?.["endpoints.loadProgress"],
  }), [vault.actions]);

  /** Reuse the awaited endpoint list when its query is fresh and idle. */
  const freshRestEndpoints = () =>
    freshStudioEndpoints(queryClient, queryKeys.endpoints(user), studioAliasHandoff.reconcile);

  /** Apply one verified owner-detail snapshot to handoff state, launch tracking, and matching picks only. */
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
        const { draft: currentDraft, judgeBackend, judgeModel } = currentStudioPicks.current;
        const judgeAlias = judgeBackend ? aliases.get(judgeModel) : undefined;
        const seatHit = Object.values(currentDraft.tasks).some((choices) =>
          Object.values(choices.seats ?? {}).some(
            (pick) => "harness" in pick && pick.gateway === "litellm" && !pick.credentialId
              && pick.providerModelId !== undefined && aliases.has(pick.providerModelId),
          ),
        );
        setDraft((previousDraft) => {
          let changed = false;
          const tasks = Object.fromEntries(
            Object.entries(previousDraft.tasks).map(([taskId, choices]) => {
              if (!choices.seats) return [taskId, choices];
              let taskChanged = false;
              const seats = Object.fromEntries(
                Object.entries(choices.seats).map(([seatName, pick]) => {
                  if (
                    "harness" in pick
                    && pick.gateway === "litellm"
                    && !pick.credentialId
                    && pick.providerModelId
                    && aliases.has(pick.providerModelId)
                  ) {
                    taskChanged = true;
                    changed = true;
                    return [seatName, { ...pick, providerModelId: aliases.get(pick.providerModelId)! }];
                  }
                  return [seatName, pick];
                }),
              );
              return [taskId, taskChanged ? { ...choices, seats } : choices];
            }),
          );
          return changed ? { ...previousDraft, tasks } : previousDraft;
        });
        if (judgeAlias) judge.pickJudgeModel(judgeAlias);
        return Boolean(judgeAlias || seatHit);
      },
    });

  /** Reconcile a model's alias after a Studio action before any launch can proceed. */
  const refreshStudioSettings = (
    endpointId: string,
    selectedModel: EndpointModel,
    extraPreviousAliases: readonly string[] = [],
  ) =>
    refreshStudioEndpointSettings({
      endpointId,
      selectedModel,
      extraPreviousAliases,
      endpoints,
      isMounted: () => mounted.current,
      isSelectionStale: () => currentSelectionKey.current !== selectionScope,
      freshRestEndpoints,
      fetchEndpoint,
      studioSave,
      pendingStudioRefreshes: pendingStudioRefreshes.current,
      unverifiedStudioModels: unverifiedStudioModels.current,
      applyEndpointDetail,
    });

  /** Save mounted Studio editors and verify alias refreshes before launching the selected teams. */
  async function verifyTeamLaunch(tasksToLaunch: readonly { id: string; title: string }[]) {
    if (script) return true;
    const groups = tasksToLaunch.map((task) =>
      Object.values(draft.tasks[task.id]?.seats ?? {}).filter(
        (pick): pick is RunTargetSelection => "harness" in pick,
      ),
    );
    const save = createStudioSave();
    studioSave.current = save;
    const launchedFor = selectionScope;
    try {
      return await verifyLaunchStudioRefreshes({
        groups,
        judgeBackend: body.judge ? judge.judgeBackend : "",
        judgeModel: body.judge ? judge.judgeModel : "",
        endpoints: endpoints ?? [],
        freshRestEndpoints,
        saveModelSettings: modelSettings.save,
        pendingStudioRefreshes: pendingStudioRefreshes.current,
        unverifiedStudioModels: unverifiedStudioModels.current,
        unresolvedPrefixEndpoints: unresolvedPrefixEndpoints.current,
        save,
        stale: () => !mounted.current || currentSelectionKey.current !== launchedFor,
        fetchEndpoint,
        applyEndpointDetail,
      });
    } finally {
      if (studioSave.current === save) studioSave.current = null;
    }
  }
  // Review #4173: a failed read leaves the workflow unknown. Retry keeps the
  // same selection. A verified non-team response restores ordinary submission.
  if (!initial.data) return <>
    <div className="p-3 text-xs text-muted">
      {initial.isError ? <Button type="button" onClick={() => void initial.refetch()}>Retry team setup</Button> : "Reading team workflows…"}
    </div>
    {/* A start.sh run needs none of this read, so its names stay when it fails. Review finding (show
        them while it loads too) declined, PR 4762: the panel fills some of these names, so their
        rows would show and then vanish, and a start before that would carry no picks. */}
    {initial.isError && (job ? <Standalone version={version} user={user} job={job} />
      : <StartShKept user={user} startSh={manual} />)}
  </>;
  const plans = initial.data.tasks;
  const teams = versions.filter(({ id }) => plans[id]);
  if (!teams.length && job) return <Standalone version={version} user={user} job={job}>{children}</Standalone>;
  if (!teams.length) return <Ordinary user={user} startSh={manual}>{children}</Ordinary>;
  const id = plans[active] ? active : teams[0].id;
  const members = plans[id]!.members;
  const choices = native ? draft.tasks[id] : shown.tasks[id];
  const compatible = teams.filter((task) => JSON.stringify(plans[task.id]?.members) === JSON.stringify(members));
  const modelEntries = collectTeamModelSettings({
    teams,
    draft,
    judgeBackend: judge.judgeBackend,
    judgeModel: judge.judgeModel,
    endpoints,
    studioBindings,
    actions: modelActions,
    disabled: script,
  });
  const activeStudioLoads = new Set<string>();
  for (const entry of modelEntries) {
    if (!activeStudioLoadKeys.has(entry.key)) continue;
    for (const alias of entry.aliases) activeStudioLoads.add(alias);
  }
  const pendingTargets = judgeAlias ? [...picks, { harness: "", providerModelId: judgeAlias }] : picks;
  const judgeReloadRefusal = judgeAlias && activeStudioLoads.has(judgeAlias) ? STUDIO_RELOAD_REFUSAL : null;
  // Review finding declined (PR 4891): studioLoadRefusal covers seat picks only (same as
  // benchmark-run-launcher.tsx:474 and run-setup.tsx:743). When endpoints is undefined,
  // collectTeamModelSettings returns [] so no judge edit or pending save exists; Code rule 14
  // bars adding a new launch refusal gate for judge endpoint state.
  const launchRefusal = script
    ? null
    : studioStatus.refusal
      ?? judgeReloadRefusal
      ?? samplingPendingRefusal(pendingTargets, pendingSampling);
  let loadNotices: readonly string[] = [];
  if (!script) {
    if (picks.length > 0) {
      loadNotices = studioStatus.notices;
    } else if (judgeAlias) {
      loadNotices = studioLoadNotices([], [], endpoints, judgeAlias).map(studioLoadNoticeText);
    }
  }
  const { env, refusal } = judgeRequest(judge, startShMode);
  const valid = [rounds, parallel].every((value) => Number.isSafeInteger(Number(value)) && Number(value) > 0);
  const body: TeamRequest = {
    ...draft, rounds: Number(rounds), concurrency: Number(parallel),
    ...(env && { judge: { env, credential_id: judge.judgeCredentialId || undefined } }),
  };
  const current = valid && !refusal && JSON.stringify(submitted) === JSON.stringify(body);
  const confirmed = !script && current && !result.isError ? result.data : undefined;
  const startSh = setups.get(id);
  const offer = startSh?.offer;
  const rows = teams.flatMap((task) => {
    const setup = setups.get(task.id);
    const mode = modes.get(task.id);
    if (!setup || !mode) return [];
    const choices = shown.tasks[task.id];
    const members = plans[task.id]!.members;
    const wait = members.flatMap((seat) => {
      const held = pickOf(draft.tasks[task.id], seat.name);
      const projected = pickOf(choices, seat.name);
      if (native && held && (!projected || held.credentialId !== projected.credentialId ||
        (held.credentialId && credentials && !credentials.some((item) => item.id === held.credentialId && item.usable)))) {
        return [`${seat.name}: This selection is unavailable for start.sh. Choose another or use the task default.`];
      }
      const pick = pickOnLogin(choices, seat.name);
      if (!pick) return [];
      const { text } = seatLine(refusals, pick, null, seat);
      const needs = pick.providerModelId ? text?.match(/.*reasoning.effort.*/)?.[0] : text ?? NO_MODEL_REFUSAL;
      return needs ? [`${seat.name}: ${needs}`] : [];
    })[0];
    const panel = { ...judgePanel(judge, mode), seats: choices.seats, refusal: refusal ?? wait ?? null };
    const site = mode.siteGrades && Boolean(env || !mode.offer.verifier_required_names?.length);
    const missing = setup.unavailable(panel);
    return [{ ...task, choices, members, panel, site, missing, setup, wait }];
  });
  const byId = new Map(rows.map((row) => [row.id, row]));
  const panel = byId.get(id)?.panel;
  const conflicts = native ? [
    enabled.length !== selection && "Select package launches together, separately from ordinary tasks.",
    new Set(rows.map((row) => row.site)).size > 1 && "Choose the same grading location for every package.",
    new Set(rows.map((row) => lineupKey(row.choices))).size > 1 && "Use the same named member edits for every package.",
    ...rows.map((row) => (row.wait || row.missing) && `${row.title} · ${row.wait ?? `Saved login unavailable for ${row.missing}.`}`),
  ].filter(Boolean).join(" ") : "";
  const pending = enabled.some(({ id }) => !reads[id].setup || reads[id].result.isFetching || reads[id].result.isError);
  const packages = native ? Object.fromEntries(rows.map((row) => [row.id, row.setup.request(row.panel)])) : undefined;

  /** Copy only across identical workflow seats, retaining task-specific rules. */
  function update(next: Choices, ids = [id]) {
    const tasks = { ...draft.tasks };
    for (const key of ids) tasks[key] = manual ? editedChoices(draft.tasks[key], shown.tasks[key], next) : next;
    setDraft({ ...draft, tasks });
  }

  // Review #4173: the ordinary launcher cannot submit a team plan. Its children
  // stay unmounted for the whole selection, including a mix with ordinary tasks.
  return (
    <section aria-label="Team lineup" className="@container min-h-0 min-w-0 overflow-auto border-y border-border bg-panel p-4 text-xs">
      <fieldset disabled={launchLocked} className="contents">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="font-semibold text-text">Team lineup</h3>
        {!destination && !script && <Chip tone="accent">Preview only</Chip>}
        {confirmed && <span className="ml-auto font-mono text-ok" aria-live="polite">
          {`${confirmed.trials} trial${confirmed.trials === "1" ? "" : "s"}`}
        </span>}
      </div>
      {!native && selection !== teams.length && <p className="mt-2 text-warn">Only the {teams.length} team tasks are included. Select ordinary tasks separately to run them.</p>}
      <div className="my-3 grid gap-1">
        {teams.map((task) => {
          const plan = confirmed?.tasks[task.id];
          const read = reads[task.id]?.result;
          const row = byId.get(task.id);
          return (
            <div key={task.id} className="flex min-w-0 flex-wrap items-center gap-2">
              <button type="button" aria-pressed={task.id === id} className="min-w-0 flex-1 truncate rounded border border-border px-2 py-1.5 text-left text-muted aria-pressed:border-accent aria-pressed:bg-accent-dim aria-pressed:text-accent"
                onClick={() => setActive(task.id)}>{task.title} · v{task.version}</button>
              {plan && <>
                <span className={caption}>{plan.lineups} × {submitted.rounds} = {plan.trials}</span>
                <a download={`team-${task.id}.toml`} className={buttonVariants({ size: "sm" })}
                  href={`data:text/plain;charset=utf-8,${encodeURIComponent(plan.experiment)}`}>Download TOML</a>
              </>}
              {read && <div className="grid gap-1">
                <label className="flex items-center gap-2">
                  <input type="checkbox" checked={setups.has(task.id)} onChange={() => toggle(task.id)} />
                  Run the package&apos;s start.sh
                </label>
                {!setups.has(task.id) ? <p className="text-model">Ordinary team launch without start.sh</p>
                  : read.isError ? <p role="alert" className="text-err">
                    {read.error.message} <Button type="button" size="sm" onClick={() => void read.refetch()}>Retry</Button>
                  </p> : read.isFetching ? <p role="status" className="text-accent">Reading package setup…</p>
                  : !row ? <p role="alert" className="text-err">Package unavailable. Only the contributor of this version can run start.sh.</p>
                  : <p className="text-model">{row.setup.exact ? "Exact arguments" : <>start.sh --yes --job-name &lt;job id&gt;{row.site && " --disable-verification"}</>}
                    {row.site ? " · The site grades the run." : " · The script grades the run."}</p>}
              </div>}
            </div>
          );
        })}
      </div>
      <fieldset className="contents" disabled={setups.has(id) && !startSh}>
      <Grading judge={judge} refusal={refusal} taskDefault={Boolean(startShMode && !startShMode.siteGrades)}
        judgeTaskDefault={shared.some((mode) => startShUnsetTaskDefault(mode.offer, mode.siteGrades))} />
      {picks.length > 0 && (
        <SeatRefusalRead
          user={user}
          picks={picks}
          startSh={script ? rows : undefined}
          endpoints={endpoints}
          endpointsError={vault.endpointsError ?? null}
          activeStudioLoads={activeStudioLoads}
          judgeAlias={judgeAlias}
          onRead={setRefusals}
          onStudioStatus={setStudioStatus}
        />
      )}
      <Editor key={id} user={user} members={members} value={choices} change={update} refusals={refusals}
        keys={confirmed && (confirmed.tasks[id]?.seat_keys ?? {})} initialKeys={offer ? undefined : plans[id]?.seat_keys} offer={offer}
        credentials={credentials} credentialOptions={credentialOptions} endpoints={endpoints}
        vaultError={Boolean(vault.error)} vaultLoading={vault.isLoading} />
      <TeamModelSettingsPanel
        entries={modelEntries}
        actions={modelActions}
        onModelSettingsReady={modelSettings.register}
        onModelSamplingPending={onModelSamplingPending}
        onStudioLoadSettled={refreshStudioSettings}
        onStudioLoadActive={onStudioLoadActive}
      />
      {compatible.length > 1 && <Button type="button" size="sm" className="mt-2 mr-2"
        onClick={() => update(choices, compatible.map((task) => task.id))}>Apply to {compatible.length} matching teams</Button>}
      </fieldset>
      {startSh && <div className="mt-3 border-t border-border">{startSh.form(panel)}</div>}
      {!manual && (!job || !native) && <div className="mt-3 flex flex-wrap items-end gap-3 border-t border-border pt-3">
        {!job && <>
        <label className="grid gap-1">Rounds<input className={input + " w-24"} type="number" min={1} value={rounds} onChange={(event) => setRounds(event.target.value)} /></label>
        <label className="grid gap-1">Max concurrent trials<input className={input + " w-32"} type="number" min={1} value={parallel} onChange={(event) => setParallel(event.target.value)} /></label>
        </>}
        {!native && <Button type="button" disabled={!valid || !!refusal || (current && result.isFetching)}
          onClick={() => {
            setReview((n) => n + 1);
            if (current && result.isError) void result.refetch();
            else setSubmitted(body);
          }}>{current && result.isFetching ? "Loading details…" : "Show details"}</Button>}
        {!destination && <span className="text-muted">Team launches are unavailable here. Preview and download the plan without using credits.</span>}
      </div>}
      {review > 0 && confirmed && (
        <section key={review} aria-label="Run details" tabIndex={-1}
          ref={focusReview} className="mt-3 grid gap-3 rounded border border-accent bg-elev p-3">
          <div className="flex flex-wrap items-center gap-3">
            <h4 className="text-sm font-semibold">Run details</h4>
            <span className="font-mono text-ok">Total trials · {confirmed.trials}</span>
            <span>Rounds · {submitted.rounds}</span>
            <span>Concurrency · {submitted.concurrency}</span>
            <Button className="ml-auto" type="button" size="sm" onClick={() => setReview(0)}>Close details</Button>
          </div>
          <p className="break-words text-model">{submitted.judge
            ? ["Judge", judge.judgeBackend, judge.judgeModel, judge.judgeEffort,
              judge.judgeChoices.find((c) => c.id === judge.judgeCredentialId)?.label].filter(Boolean).join(" · ")
            : "No judge selected"}</p>
          {teams.map((task) => {
            const plan = confirmed.tasks[task.id];
            if (!plan) return null;
            const seats = submitted.tasks[task.id].seats ?? {};
            return <details key={task.id} open={task.id === id} className="min-w-0 border-t border-border pt-2">
              <summary className="cursor-pointer break-words font-semibold text-accent">
                {task.title} · v{task.version} · {plan.members.length} seats · {plan.lineups} × {submitted.rounds} = {plan.trials}
              </summary>
              {plan.compute ? <div className="my-2 grid gap-1 font-mono">
                <p>Estimated per trial · {plan.compute.machine_type} · {plan.compute.vcpus} vCPUs · {plan.compute.memory_mib / 1024} GiB</p>
                <p>Peak · {plan.compute.peak_vms} VMs · {plan.compute.peak_vcpus} vCPUs · {plan.compute.peak_memory_mib / 1024} GiB</p>
              </div> : <p className="my-2 text-warn">Compute shape unavailable</p>}
              {plan.pricing && <div className="my-2 grid gap-1 font-mono">
                <p className={plan.pricing.unpriced_seats ? "text-warn" : "text-ok"}>
                  {plan.pricing.priced_seats} priced · {plan.pricing.unpriced_seats} unpriced seats
                </p>
                {plan.pricing.seats.filter((seat) => seat.input_usd_per_million !== null).map((seat) =>
                  <p key={seat.name}>{seat.name} · ${seat.input_usd_per_million} input · ${seat.output_usd_per_million} output / 1M tokens</p>)}
                {plan.pricing.judge && (plan.pricing.judge.input_usd_per_million !== null
                  ? <p>Judge · ${plan.pricing.judge.input_usd_per_million} input · ${plan.pricing.judge.output_usd_per_million} output / 1M tokens</p>
                  : <p className="text-warn">Judge unpriced</p>)}
              </div>}
              <dl className="my-2 grid grid-cols-[minmax(0,1fr)_minmax(0,3fr)] gap-1 break-words font-mono">
                {plan.members.map((member) => {
                  const pick = Object.hasOwn(seats, member.name) ? seats[member.name] : undefined;
                  const seatKey = pick?.credentialId
                    ? credentials?.find((item) => item.id === pick.credentialId)
                    : plan.seat_keys?.[member.name];
                  const line = seatLine(refusals, pick, plan.seat_keys?.[member.name]?.refusal);
                  const runsOn = seatKey?.label ? keyName(seatKey) : serverName(pick, endpoints);
                  return <div key={member.name} className="contents">
                    <dt>{member.name}</dt><dd className="text-muted">
                      {description(member, pick, plan.seat_keys?.[member.name], endpoints, line.asksLevel)}{runsOn && ` · ${runsOn}`}
                      <SeatRefusal text={line.text} />
                    </dd>
                  </div>;
                })}
              </dl>
              <a download={`team-${task.id}.toml`} className={buttonVariants({ size: "sm" })}
                href={`data:text/plain;charset=utf-8,${encodeURIComponent(plan.experiment)}`}>Download {task.title} TOML</a>
            </details>;
          })}
        </section>
      )}
      {!manual && !valid && <p role="alert" className="mt-2 text-err">Enter positive whole numbers for rounds and concurrency.</p>}
      {!script && current && result.error && <p role="alert" className="mt-2 text-err">{result.error.message}</p>}
      </fieldset>
      {!manual && destination && <TeamLaunch packages={packages} taskSelection={taskSelection} destination={destination} user={user} tasks={teams} request={body}
        valid={valid && !refusal && !pending} onLockChange={setLaunchLocked} onLaunchingChange={onLaunchingChange}
        launchRefusal={conflicts || launchRefusal} loadNotices={loadNotices}
        beforeLaunch={verifyTeamLaunch} />}
    </section>
  );
}

/** Compare sparse wire values independently of seat and option insertion order. */
function lineupKey(choices: Choices) {
  return JSON.stringify(wireLineup(choices.seats ?? {}), (_, value) => value && typeof value === "object" && !Array.isArray(value)
    ? Object.fromEntries(Object.keys(value).sort().map((key) => [key, value[key]])) : value);
}

/** Move the review into view even when the unchanged plan came from cache. */
function focusReview(node: HTMLElement | null) {
  node?.focus({ preventScroll: true });
  node?.scrollIntoView?.({ block: "nearest" });
}

/** Display the actual selection, or the member's task-defined arguments with the effort the launch found on *key*.
 *  *unnamed*: a pick with no level names none, since the default is not what it runs at. */
function description(member: Seat, pick?: SeatPick, key?: SeatKey, endpoints: readonly ModelEndpoint[] = [], unnamed?: boolean) {
  if (member.cli === "script") return "Fixed script";
  if (pick && "harness" in pick) {
    const served = findSelfHostedModel(endpoints, pick.providerModelId);
    const servedLabel = served && configurationModelLabel("self-hosted", served.model.modelId);
    const effort = pick.options?.reasoning_effort?.toString();
    const level = unnamed && !effort ? null : seatEffortLabel(member.cli, effort);
    return [pick.harness, servedLabel ?? pick.providerModelId, level].filter(Boolean).join(" · ");
  }
  return [member.cli, member.model, authoredEffort(member, key)].filter(Boolean).join(" · ");
}

/** Use the launch's resolved effort when available, including a CLI default. */
function authoredEffort(member: Seat, key?: SeatKey) {
  const effort = key?.id ? key.effort : member.reasoning;
  // Only the launch's check finds a level written into the model's name, so none is claimed before it.
  const unread = !key?.id && !effort && member.model_in_command && !member.reasoning_in_command;
  return unread ? undefined : seatEffortLabel(member.cli, effort);
}

/** The server a self-hosted pick runs on, which its seat names where another names a key. */
function serverName(pick?: SeatPick, endpoints?: readonly ModelEndpoint[]) {
  const alias = pick && "harness" in pick ? pick.providerModelId : undefined;
  return alias && isSelfHostedAlias(alias) ? selfHostedSourceLabel(endpoints, alias) : undefined;
}

/** A saved key as a seat's line names it. */
function keyName({ label, provider }: { label: string; provider: CredentialProvider }) {
  return `${label} · ${providerLabel(provider)}`;
}

/** Each different harness pick across the versions' seats, once. */
function harnessPicks({ tasks }: TeamRequest): RunTargetSelection[] {
  const picks = Object.values(tasks).flatMap(({ seats }) => Object.values(seats ?? {}));
  return [...new Map(picks.flatMap((pick) => "harness" in pick ? [[JSON.stringify(pick), pick] as const] : [])).values()];
}

/** The pick of one seat, if it has one. */
function pickOf({ seats }: Choices, name: string): SeatPick | undefined {
  return seats && Object.hasOwn(seats, name) ? seats[name] : undefined;
}

/** A seat's harness pick with its own login, which a start.sh run is judged on. */
function pickOnLogin(choices: Choices, name: string): RunTargetSelection | undefined {
  const pick = pickOf(choices, name);
  return pick?.credentialId && "harness" in pick ? pick : undefined;
}

/** What a refusal is kept under: its pick, and in a start.sh run its seat, whose package decides too. */
function refusalKey(pick: SeatPick, seat?: Seat): string {
  return JSON.stringify(seat ? [seat, pick] : pick);
}

/** One roster read judges every picked seat, mounted only while a seat has a harness pick.
 *  It hands up Run setup's own refusal of each pick; nothing here is blocked. */
function SeatRefusalRead({
  user, picks, startSh, endpoints, endpointsError, activeStudioLoads, judgeAlias, onRead, onStudioStatus,
}: {
  user: string; picks: RunTargetSelection[]; startSh?: { choices: Choices; members: Seat[] }[];
  endpoints?: readonly ModelEndpoint[]; endpointsError: Error | null;
  activeStudioLoads: ReadonlySet<string>; judgeAlias?: string;
  onRead: (refusals: Refusals) => void;
  onStudioStatus: (status: StudioStatus) => void;
}) {
  const vault = useVault(user);
  // Review (PR 4521), declined: the open picker's live list is not passed here. Holding it was built and taken out:
  // the held copy outlived its source (a failed refresh, its deadline, a change with the picker closed) and the
  // message went out of date. The launch reads the key's list itself and refuses a model it lacks.
  const { roster, refusalFor } = useTargetPick(user, picks, NO_KEY_LISTS, vault.resources.credentials);
  // Handed up as text, so the effect runs when a message changes, not when the roster's objects do.
  const read = JSON.stringify(Object.fromEntries(startSh ? startSh.flatMap(({ members, choices }) => members.flatMap((seat) => {
    const pick = pickOnLogin(choices, seat.name);
    const refusal = pick && startShRefusal(cardRow(roster, pick), pick, seat, refusalFor);
    return refusal ? [[refusalKey(pick, seat), refusal]] : [];
  })) : picks.flatMap((pick) => {
    const pickRefusal = refusalFor([pick]);
    const row = cardRow(roster, pick);
    const route = row && ownKeyRoute(row, pick);
    // A cut page proves no absence, so "does not offer" is never said of one.
    const unproven = route?.catalog.truncated && pickRefusal === routeLacksModelRefusal(row!, pick);
    return unproven || !pickRefusal ? [] : [[refusalKey(pick), pickRefusal]];
  })));
  const studio = JSON.stringify(startSh ? EMPTY_STUDIO_STATUS : {
    refusal: studioLoadRefusal(roster, picks, endpoints, activeStudioLoads, endpointsError),
    notices: studioLoadNotices(roster, picks, endpoints, judgeAlias).map(studioLoadNoticeText),
  } satisfies StudioStatus);
  useEffect(() => {
    onRead(JSON.parse(read) as Refusals);
    return () => onRead({});
  }, [onRead, read]);
  useEffect(() => {
    onStudioStatus(JSON.parse(studio) as StudioStatus);
    return () => onStudioStatus(EMPTY_STUDIO_STATUS);
  }, [onStudioStatus, studio]);
  return null;
}

/** The seat's line is the launch's reason for refusing it, else Run setup's refusal of its pick.
 *  A pick Run setup asks for a level has no default effort to name. *seat* is a start.sh run's. */
function seatLine(refusals: Refusals, pick?: SeatPick, reason?: string | null, seat?: Seat) {
  const own = reason == null && pick ? refusals[refusalKey(pick, seat)] : undefined;
  return { text: reason ?? own, asksLevel: own?.includes(unsetOptionWords(EFFORT_OPTION)) ?? false };
}

/** A seat's line, or nothing when it has none. */
function SeatRefusal({ text }: { text?: string | null }) {
  return text ? <span className="mt-1 block break-words text-warn">{text}</span> : null;
}

/** Keep the whole roster visible while editing just one member. */
function Editor({ user, members, value, change, refusals, keys, initialKeys, offer, credentials, credentialOptions, endpoints, vaultError, vaultLoading }: {
  user: string; members: Seat[]; value: Choices; change: (next: Choices) => void;
  refusals: Refusals; keys?: Record<string, SeatKey>; initialKeys?: Record<string, SeatKey>;
  /** Set for a start.sh run, whose agents keep their package's login and effort until one is picked. */
  offer?: StartSh["offer"];
  credentials?: readonly Credential[]; credentialOptions?: readonly CredentialOption[]; endpoints?: readonly ModelEndpoint[];
  vaultError: boolean; vaultLoading: boolean;
}) {
  const [selected, setSelected] = useState<string>();
  const active = members.find((member) => member.name === selected);
  const seats = value.seats ?? {};
  const credentialPrefix = useId();
  const saved = new Map(credentials?.map((item) => [item.id, item]));
  const pick = active && pickOf(value, active.name);
  const resolved = active && (pick ? keys : keys ?? initialKeys)?.[active.name];
  const taskDefault = active && pick ? initialKeys?.[active.name] : resolved;

  /** Only explicit picks travel with the plan. */
  function edit(name: string, pick?: SeatPick) {
    const next = { ...seats, ...(pick && { [name]: pick }) };
    if (!pick) delete next[name];
    change(Object.keys(next).length ? { seats: next } : {});
  }

  return <>
    <div className="mb-2 flex items-center justify-between">
      <h4 className="text-sm font-semibold">Team members</h4>
      <span className={caption}>{members.length} seats</span>
    </div>
    <div className={active ? "grid min-w-0 items-start gap-4 @[960px]:grid-cols-[minmax(0,4fr)_minmax(0,5fr)]" : ""}>
      <div className="min-w-0 divide-y divide-border-soft rounded border border-border">
        {members.map((member, index) => {
          const pick = pickOf(value, member.name);
          const fixed = member.cli === "script";
          const credential = pick?.credentialId ? saved.get(pick.credentialId) : undefined;
          const labelId = credentialPrefix + index;
          const refusalId = `${labelId}-refusal`;
          const unavailable = pick?.credentialId && !credential?.usable;
          const chosen = keys?.[member.name];
          const line = seatLine(refusals, pick, chosen?.refusal, offer && member);
          const unnamed = pick && !offer ? "Harness default" : "Task default";
          const runsOn = serverName(pick, endpoints) ?? unnamed;
          return <button type="button" key={member.name} disabled={fixed}
            className="flex w-full flex-wrap items-center gap-x-3 gap-y-1 p-3 text-left enabled:cursor-pointer enabled:hover:bg-elev aria-pressed:bg-accent-dim"
            aria-label={fixed ? member.name : `Configure ${member.name}`}
            aria-describedby={fixed ? undefined : `${labelId} ${refusalId}`}
            aria-pressed={selected === member.name}
            onClick={() => setSelected(selected === member.name ? undefined : member.name)}>
            <span className="min-w-0 flex-1 break-words">
              <strong>{member.name}</strong>
              <span className={caption}> {[member.role !== member.name && member.role, member.start].filter(Boolean).join(" · ")}</span>
              <span className="mt-1 block break-all font-mono text-xs text-model">{description(member, pick, chosen, endpoints, line.asksLevel || Boolean(offer))}</span>
              <span id={refusalId}><SeatRefusal text={line.text} /></span>
            </span>
            {!fixed && <span id={labelId} className="grid min-w-0 max-w-[50%] gap-1 text-left">
              <span className={caption}>Credential</span>
              <span className={unavailable ? "break-words text-warn" : "break-words text-accent"}>
                {credential && <>{credential.label} · {providerLabel(credential.provider)}{!credential.usable && " · Unavailable"}</>}
                {!credential && pick?.credentialId && (vaultLoading ? "Loading…" : "Unavailable")}
                {!pick?.credentialId && (chosen?.label ? keyName(chosen) : runsOn)} ›
              </span>
            </span>}
          </button>;
        })}
      </div>
      {active && <div className="grid min-w-0 gap-4 rounded border border-border bg-elev/30 p-3">
        <TeamSeatPicker key={active.name} user={user} credentials={credentials} seat={active}
          defaultDescription={description(active, undefined, pick && "harness" in pick ? undefined : taskDefault)}
          effort={authoredEffort(active, resolved)} resolvedId={resolved?.id}
          credentialOptions={credentialOptions}
          endpoints={endpoints} vaultError={vaultError}
          pick={pick} offer={offer}
          change={(pick) => edit(active.name, pick)} />
      </div>}
    </div>
  </>;
}
