"use client";

import { keepPreviousData, useQueries, useQuery } from "@tanstack/react-query";
import { useEffect, useId, useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import type { Credential, CredentialOption, CredentialProvider, ModelEndpoint, RunTargetSelection, VerifierModes } from "@/contracts";
import { useVault } from "@/data/hooks";
import type { RunGroupLane, SubmitRunGroupInput } from "@/data/run-groups-client";
import { judgeConfigurationRefusal, judgeSelectionEnvironment, type RunLaunchRequest } from "@/data/run-setup";
import type { StartEnv, StartEnvOptions } from "@/data/start-env-client";
import { startEnvQuery } from "@/data/start-env-query";
import { preview, wireLineup, type Choices, type Seat, type SeatKey, type SeatPick, type TeamRequest } from "@/data/team-plans-client";
import { providerLabel } from "@/lib/credential-catalog";
import { seatEffortLabel } from "@/lib/effort-label";
import { cardRow } from "@/lib/harness-versions";
import { studioLoadNotices, studioLoadNoticeText, studioLoadRefusal } from "@/lib/harness-routing";
import { EFFORT_OPTION, unsetOptionWords } from "@/lib/launch-options";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { configurationModelLabel, findSelfHostedModel, isSelfHostedAlias, selfHostedSourceLabel } from "@/lib/self-hosted";
import {
  editedChoices, judgeNames, sharedOffer, startShChoices, startShJudge, startShRefusal, startShSiteGrades, startShUnsetTaskDefault,
} from "@/lib/start-sh-picks";
import { mayRunStartSh, TEAM_HARNESS } from "@/lib/team-run";
import { NO_MODEL_REFUSAL, useTargetPick, type useJudgeSetup } from "./run-setup";
import { ownKeyRoute, routeLacksModelRefusal } from "./target-refusal";
import { TeamSeatPicker } from "./team-seat-picker";

/** One selected version, as every launcher knows it. */
export type LineupTask = {
  readonly id: string; readonly title: string; readonly tags?: readonly string[];
  readonly contributorId?: string; readonly verifierModes?: VerifierModes | null;
};
type Judge = ReturnType<typeof useJudgeSetup>;
/** A version whose agents its task.toml names. *offer* is set when the version starts them itself. */
type Team = { task: LineupTask; members: Seat[]; keys?: Record<string, SeatKey>; offer?: StartEnvOptions };
/** One run group's worth of a launch: teams that share a roster, their picks and who grades. */
export type TeamLaunch = {
  readonly taskIds: string[];
  /** Absent when the version has no team, so there is no seat to change. */
  readonly seats?: NonNullable<Choices["seats"]>;
  readonly startEnv?: StartEnv;
  readonly env?: Record<string, string>;
  readonly judgeCredentialId?: string;
};
/** The seats picked: for every selected team, and for a task given a lineup of its own. */
export type LineupPicks = { readonly shared: Choices; readonly own: Readonly<Record<string, Choices>> };
/** The lane facts that decide where a team can run. */
type TeamLane = Pick<RunGroupLane, "provider" | "ready" | "canPrepare" | "supportsTeamHarness" | "supportsStartSh">;
/** What a name the package leaves open holds: a login's option value, or typed text. */
type NamePick = { login?: string; value?: string };
/** Run setup's refusal of each picked seat, by `refusalKey`. */
type Refusals = Readonly<Record<string, string>>;
type StudioStatus = { readonly refusal: string | null; readonly notices: readonly string[] };
/** A harness pick to judge, with its seat where the seat's own package decides too. */
type Picked = { pick: RunTargetSelection; seat?: Seat };

const EMPTY_STUDIO_STATUS: StudioStatus = { refusal: null, notices: [] };
const NO_LOADS: ReadonlySet<string> = new Set();
const caption = "font-mono text-[11px] text-muted";
/** A seat is judged from its roster row alone, so no key's own list is passed.
 *  Run setup, which also reads the key's live list, can refuse more. */
const NO_KEY_LISTS = new Map<string, never>();

/** A login's option value: the credential and which part of it the name takes. */
function loginId({ credential_id, part }: StartEnvOptions["logins"][number]) {
  return `${credential_id}:${part}`;
}

/** The names a package leaves open that no other part of the form fills. */
function openNames(offer: StartEnvOptions, judge: Judge): string[] {
  const filled = judgeNames(judge.judgeSources, offer);
  return offer.names.filter(({ name, optional }) => !optional && !filled.has(name)).map(({ name }) => name);
}

/** What the package's open names send: a saved login, a plain value, or nothing for an empty one. */
function filledNames(offer: StartEnvOptions, judge: Judge, names: ReadonlyMap<string, NamePick>): StartEnv {
  // No prototype, so the name `__proto__` is sent like any other.
  const env: StartEnv = Object.create(null);
  for (const name of openNames(offer, judge)) {
    const pick = names.get(name);
    const login = offer.logins.find((item) => loginId(item) === pick?.login);
    if (login) env[name] = { credential: login.credential_id, part: login.part };
    // Only the launcher knows whether an empty name has a default, so it is left out.
    else if (pick?.value) env[name] = { value: pick.value };
  }
  return env;
}

/** Whether the site grades a package's run, given the judge picked and the names filled. */
function siteGrades({ task, offer }: Team, judge: Judge, names: ReadonlyMap<string, NamePick>): boolean {
  if (!offer) return true;
  const filled = new Set(Object.keys(filledNames(offer, judge, names)));
  const env = judge.judgeBackend
    ? judgeSelectionEnvironment(judge.judgeSources, judge.judgeBackend, judge.judgeModel, judge.judgeEffort, "")
    : undefined;
  if (!env) return startShSiteGrades(offer, task.verifierModes, filled);
  const login = offer.judge_logins.find((item) => item.credential_id === judge.judgeCredentialId);
  const prefix = offer.judge_env_prefix ?? "";
  const loginNames = Object.keys(login?.env ?? {});
  return startShSiteGrades(offer, task.verifierModes, filled, new Set([
    ...Object.keys(env), ...loginNames,
    ...(prefix ? loginNames.map((name) => name.startsWith(prefix) ? name.slice(prefix.length) : name) : []),
  ]));
}

/** What the judge picked sends for one team, and why it holds the launch. */
function judgeFor(judge: Judge, offer: StartEnvOptions | undefined, bySite: boolean) {
  const { judgeCredentialId } = judge;
  const args = [judge.judgeSources, judge.judgeBackend, judge.judgeModel, judge.judgeEffort] as const;
  // A judge the script grades with runs on the package's own login when none is picked, so none is asked for.
  const refusal = judge.judgeBackend
    ? judge.judgeCatalogRefusal ?? judgeConfigurationRefusal(...args, judgeCredentialId || (bySite ? "" : "own"))
    : null;
  // Only our gateway takes the prefix a picked key adds, so a package's judge names its provider's own route.
  const env = judgeSelectionEnvironment(...args, offer ? "" : judgeCredentialId);
  if (bySite) return { refusal, startEnv: {}, request: env && { env, ...(judgeCredentialId && { judgeCredentialId }) } };
  const startEnv: StartEnv = {
    ...Object.fromEntries(Object.entries(env ?? {}).map(([name, value]) => [name, { value }])),
    ...offer?.judge_logins.find((login) => login.credential_id === judgeCredentialId)?.env,
  };
  return { refusal, startEnv, request: undefined };
}

/** The picks for the seats a roster has. */
function forRoster({ seats = {} }: Choices, members: readonly Seat[]): Choices {
  const kept = members.flatMap(({ name }) => Object.hasOwn(seats, name) ? [[name, seats[name]] as const] : []);
  return kept.length ? { seats: Object.fromEntries(kept) } : {};
}

/** *held* as *fitted* sends it, but a pick that would be dropped or lose its login stays as the person made it. */
function shownPicks(held: Choices, fitted: Choices): Choices {
  return held.seats ? { seats: Object.fromEntries(Object.entries(held.seats).map(([name, pick]) => {
    const sent = pickOf(fitted, name);
    return [name, sent && sent.credentialId === pick.credentialId ? sent : pick];
  })) } : held;
}

/** Every seat of the selected teams once, by name, and for a seat whose own setup differs between tasks, each
 *  setup with the tasks that give it. */
function sharedRoster(teams: readonly Team[]) {
  const members = new Map<string, Seat>();
  const setups = new Map<string, Map<string, string[]>>();
  for (const { task, seat, offer } of teams.flatMap((team) => team.members.map((seat) => ({ ...team, seat })))) {
    if (!members.has(seat.name)) members.set(seat.name, seat);
    const words = description(seat, undefined, undefined, undefined, undefined, Boolean(offer));
    const told = setups.get(seat.name) ?? new Map<string, string[]>();
    setups.set(seat.name, told.set(words, [...(told.get(words) ?? []), task.title]));
  }
  return { members: [...members.values()], varied: new Map([...setups].filter(([, told]) => told.size > 1)) };
}

/** The team part of any launcher: reads which selected versions name their own agents, holds one lineup
 *  for all of them, and says what to send. A selection with none costs no request. */
export function useTeamLineup({ user, tasks, judge: rawJudge, enabled = true, kept, onEdit }: {
  user: string; tasks: readonly LineupTask[]; judge: Judge; enabled?: boolean;
  /** Picks to reopen on. */
  kept?: LineupPicks;
  /** Told when the person changes a seat or a setting. */
  onEdit?: () => void;
}) {
  const tagged = enabled ? tasks.filter((task) => task.tags?.includes(TEAM_HARNESS)) : [];
  // A lone version is always asked: one stored before its tag existed can still start its own agents.
  const own = enabled
    ? tasks.filter((task) => task.contributorId === user && (tasks.length === 1 || mayRunStartSh(task.tags)))
    : [];
  const body: TeamRequest = { tasks: Object.fromEntries(tagged.map(({ id }) => [id, {}])), rounds: 1, concurrency: 1 };
  const plans = useQuery({
    queryKey: ["team-plans", user, body],
    queryFn: ({ signal }: { signal: AbortSignal }) => preview(body, signal),
    enabled: tagged.length > 0, retry: false, staleTime: Infinity, gcTime: 0, placeholderData: keepPreviousData,
  });
  const setups = useQueries({ queries: own.map(({ id }) => startEnvQuery(id, user)) });
  // Each read names the person's saved logins, and a plan their model lists too.
  useLiveSubjects([setups.some(({ data }) => data) && liveSubject.credentials(user)], ["start-env", user]);
  useLiveSubjects([tagged.length > 0 && liveSubject.credentials(user), tagged.length > 0 && liveSubject.listings(user)], ["team-plans", user]);
  useLiveSubjects([tagged.length > 0 && liveSubject.listings(user)], ["agents", user, "models"]);

  const [picks, setPicks] = useState<LineupPicks>(kept ?? { shared: {}, own: {} });
  const [scope, setScope] = useState("");
  const [names, setNames] = useState<ReadonlyMap<string, NamePick>>(new Map());
  const [refusals, setRefusals] = useState<Refusals>({});
  const [studio, setStudio] = useState<StudioStatus>(EMPTY_STUDIO_STATUS);

  const credentials = rawJudge.vaultCredentials;
  const teams = tasks.flatMap((task): Team[] => {
    const plan = plans.data?.tasks[task.id];
    const offer = setups[own.indexOf(task)]?.data ?? undefined;
    // The plan names the key a team of ours would get; a package's own launcher may use another.
    return plan || offer ? [{ task, members: plan?.members ?? [], keys: offer ? undefined : plan?.seat_keys, offer }] : [];
  });
  const packages = teams.filter((team) => team.offer);
  const unread = tagged.filter(({ id }) => plans.data?.tasks[id] === undefined && !teams.some((team) => team.task.id === id));
  // An untagged version keeps the ordinary form while it is asked, as nearly every one of them has no launcher.
  const asking = own.filter((task, index) => mayRunStartSh(task.tags) && setups[index]?.isPending);
  // Without this answer a version that starts its own agents looks like any other, so its launch waits for it too.
  const unanswered = own.filter((task, index) => mayRunStartSh(task.tags) && setups[index]?.isError);
  const reading = asking.length > 0 || (unread.length > 0 && !plans.isError);
  const failed = plans.isError || setups.some((setup) => setup.isError);

  /** Picks as one roster can run them. */
  const fit = (held: Choices, roster: Seat[], roof?: StartEnvOptions) =>
    roof ? startShChoices(held, roster, roof, credentials) : forRoster(held, roster);
  const several = teams.length > 1;
  const roster = sharedRoster(teams);
  const everyOffer = sharedOffer(packages.map((team) => team.offer!));
  /** What one task runs: a lineup of its own, else the shared one, as its roster can run it. */
  const chosen = (team: Team) => fit(picks.own[team.task.id] ?? picks.shared, team.members, team.offer);
  // The one shown: a single task's, or what every selected team can take.
  const alone = several ? teams.find(({ task }) => task.id === scope) : teams[0];
  const offer = alone ? alone.offer : everyOffer;
  const members = alone ? alone.members : roster.members;
  const ownPicks = alone && picks.own[alone.task.id];
  const held = ownPicks ?? picks.shared;
  // The shared lineup shows a pick that one of the tasks cannot take, since that pick is what holds the launch.
  const choices = alone ? chosen(alone)
    : shownPicks(forRoster(picks.shared, roster.members), fit(picks.shared, roster.members, everyOffer));

  const byId = new Map(teams.map((team) => [team.task.id, siteGrades(team, rawJudge, names)]));
  const everySite = packages.every(({ task }) => byId.get(task.id));
  const judge = startShJudge(rawJudge, everyOffer && { offer: everyOffer, siteGrades: everySite });

  // Each different pick once. A package's agent with no login picked runs on its package's own, which no page can judge.
  const picked: Picked[] = [...new Map(teams.flatMap((team) => team.members.flatMap((seat) => {
    const pick = pickOf(chosen(team), seat.name);
    if (!pick || !("harness" in pick) || (team.offer && !pick.credentialId)) return [];
    const item: Picked = team.offer ? { pick, seat } : { pick };
    return [[refusalKey(pick, item.seat), item] as const];
  }))).values()];

  /** Why a shared pick cannot go to one of the tasks: said, never dropped. */
  const misfit = teams.flatMap((team) => {
    if (!several || picks.own[team.task.id]) return [];
    const runs = chosen(team);
    // A pick that only loses its login is lost too: the seat would run on another account.
    const lost = Object.entries(forRoster(picks.shared, team.members).seats ?? {}).find(([name, pick]) =>
      pickOf(runs, name)?.credentialId !== pick.credentialId || !pickOf(runs, name))?.[0];
    return lost ? [`${lost}: this pick does not fit ${team.task.title}. Give that task its own lineup.`] : [];
  })[0];
  // What holds a package: the first agent with a login that still needs a model, or an effort it can run at. Its other
  // lines may come from a model list read late or not at all, and the launch reads that list itself.
  const waits = packages.flatMap((team) => team.members.flatMap((seat) => {
    const pick = pickOf(chosen(team), seat.name);
    if (!pick?.credentialId || !("harness" in pick)) return [];
    const { text } = seatLine(refusals, pick, null, seat);
    const needs = pick.providerModelId ? text?.match(/.*reasoning.effort.*/)?.[0] : text ?? NO_MODEL_REFUSAL;
    return needs ? [`${seat.name}: ${needs}`] : [];
  }))[0];
  const judgeRefusal = teams.map((team) => judgeFor(judge, team.offer, byId.get(team.task.id)!).refusal).find(Boolean);
  const refusal = reading ? "Reading team workflows…"
    : unread.length || unanswered.length ? "Retry reading the selected teams before launching."
      : misfit ?? waits ?? studio.refusal ?? judgeRefusal ?? null;

  /** Change the shown lineup; a task given its own starts from the one it had. */
  function edit(next: Choices) {
    onEdit?.();
    const edited = editedChoices(held, choices, next);
    setPicks(alone && (several || ownPicks)
      ? { ...picks, own: { ...picks.own, [alone.task.id]: edited } }
      : { ...picks, shared: edited });
  }

  /** Follow self-hosted models to their new aliases; true when a pick moved. */
  function rekey(aliases: ReadonlyMap<string, string>): boolean {
    let moved = false;
    /** One lineup with each moved alias replaced. */
    const follow = (lineup: Choices): Choices => lineup.seats ? { seats: Object.fromEntries(Object.entries(lineup.seats).map(([name, pick]) => {
      const alias = selfHostedAlias(pick);
      if (!alias || !aliases.has(alias)) return [name, pick];
      moved = true;
      return [name, { ...pick, providerModelId: aliases.get(alias)! }];
    })) } : lineup;
    const next = { shared: follow(picks.shared), own: Object.fromEntries(Object.entries(picks.own).map(([id, own]) => [id, follow(own)])) };
    if (moved) setPicks(next);
    return moved;
  }

  /** What to submit, one entry per run group: the API gives a group one roster, one set of picks and one grader. */
  function launches(): TeamLaunch[] {
    const groups = new Map<string, TeamLaunch>();
    for (const team of teams) {
      const bySite = byId.get(team.task.id)!;
      const grading = judgeFor(judge, team.offer, bySite);
      const startEnv = team.offer && Object.assign(filledNames(team.offer, judge, names), grading.startEnv);
      const request = {
        ...(team.members.length > 0 && { seats: chosen(team).seats ?? {} }),
        ...(startEnv && Object.keys(startEnv).length > 0 && { startEnv }),
        ...grading.request,
      };
      const key = JSON.stringify([Boolean(team.offer), bySite, team.members, request]);
      const group = groups.get(key);
      if (group) group.taskIds.push(team.task.id);
      else groups.set(key, { taskIds: [team.task.id], ...request });
    }
    return [...groups.values()];
  }

  return {
    teams, reading, failed, refusal, judge, choices, members, offer, setScope, edit, launches,
    /** The task whose lineup is shown, or none for the shared one. */
    scope: several && alone ? alone.task.id : "",
    /** Versions whose answer is not in, so no launcher may treat them as ordinary yet. */
    unread: new Set([...unread, ...asking, ...unanswered].map(({ id }) => id)),
    hasPackage: packages.length > 0,
    /** Whether an unpicked judge leaves the grading to the task, as the judge picker words it. */
    judgeDefaults: everyOffer
      ? { taskDefault: !everySite, judgeTaskDefault: startShUnsetTaskDefault(everyOffer, everySite) } : {},
    /** Whether *lane* can run every selected team. */
    fitsLane: (lane: TeamLane) => teams.every((team) =>
      (!team.members.length || Boolean(lane.supportsTeamHarness)) && (!team.offer || Boolean(lane.supportsStartSh))),
    /** Seats whose own setup differs between the tasks shown. */
    varied: alone ? new Map<string, ReadonlyMap<string, string[]>>() : roster.varied,
    /** Harnesses that every package shown is known to run. */
    harnesses: (alone ? [alone] : packages).map((team) => team.members.flatMap((member) => member.harnesses ?? []))
      .reduce<readonly string[] | null>((kept, other) => kept ? kept.filter((name) => other.includes(name)) : other, null) ?? [],
    keys: alone?.keys,
    hasOwn: Boolean(ownPicks),
    /** Give the shown task the shared lineup again. */
    clearOwn: () => { onEdit?.(); setPicks({ ...picks, own: Object.fromEntries(Object.entries(picks.own).filter(([id]) => id !== alone?.task.id)) }); },
    /** Ask again for each answer that failed. */
    retry: () => void Promise.all([plans, ...setups].map((read) => read.isError && read.refetch())),
    names, notices: studio.notices,
    /** Keep what one name holds. */
    setName: (name: string, pick: NamePick) => { onEdit?.(); setNames(new Map([...names, [name, pick]])); },
    picks, rekey,
    /** The self-hosted models a seat runs on, for the settings a launcher edits beside it. */
    aliases: picked.flatMap(({ pick, seat }) => (seat ? undefined : selfHostedAlias(pick)) ?? []),
    /** Each task's own picks, as they will be sent. */
    chosen: teams.map((team) => ({ ...team.task, seats: chosen(team).seats ?? {} })),
    /** Each name a selected package leaves open, with the tasks its one answer goes to. */
    openNames: [...new Set(packages.flatMap((team) => openNames(team.offer!, rawJudge)))].map((name) => ({
      name, tasks: packages.flatMap((team) => openNames(team.offer!, rawJudge).includes(name) ? [team.task.title] : []),
    })),
    logins: everyOffer?.logins ?? [],
    picked, refusals, setRefusals, setStudio, credentials, endpointsError: rawJudge.endpointsError ?? null,
    judgeAlias: !everyOffer && rawJudge.judgeBackend && rawJudge.judgeModel ? rawJudge.judgeModel : undefined,
  };
}
export type Lineup = ReturnType<typeof useTeamLineup>;

/** One task's launch as the task page submits it: the API gives the version the launcher its task.toml names. */
export function teamJob({ seats, startEnv, env, judgeCredentialId }: TeamLaunch): RunLaunchRequest {
  return {
    // Names for the version's own launcher, or no roster to send, need the team's harness said outright.
    // Review finding (this runs our team in place of its start.sh) shown invalid: for a launch that names
    // only this harness, `job_as_its_task_runs` reads task.toml and starts the version's own launcher.
    selection: seats && !startEnv ? [] : TEAM_HARNESS,
    ...(seats && { teamSeats: seats }), ...(startEnv && { startEnv }), ...(env && { env }),
    ...(judgeCredentialId && { judgeCredentialId }),
  };
}

/** The same launch as one run group of *taskIds*. */
export function teamGroupRun({ taskIds, seats, startEnv, env, judgeCredentialId }: TeamLaunch): Omit<SubmitRunGroupInput["run"], "nAttempts" | "sandbox"> {
  return {
    ...(seats ? { teamLineup: wireLineup(seats) } : !startEnv && { agents: [TEAM_HARNESS] }),
    ...(startEnv && { startSh: Object.fromEntries(taskIds.map((id) => [id, { env: startEnv }])) }),
    ...(env && { env }), ...(judgeCredentialId && { judgeCredentialId }),
  };
}

/** The lane a team launch opens on: *current* when it can run every team, else the first that can, a ready one before others. */
export function teamLane(lineup: Lineup, lanes: readonly TeamLane[], current: string | null): string | null {
  if (!lineup.teams.length) return current;
  const able = lanes.filter(lineup.fitsLane);
  if (able.some((lane) => lane.provider === current)) return current;
  return (able.find((lane) => lane.ready || lane.canPrepare) ?? able[0])?.provider ?? current;
}

/** The read of the selected teams failed: say so, and offer it again. */
export function TeamReadError({ lineup }: { lineup: Lineup }) {
  return lineup.failed ? <p role="alert" className="mb-3 text-xs text-err">
    Could not read the selected teams. <Button type="button" size="sm" onClick={lineup.retry}>Retry</Button>
  </p> : null;
}

/** The roster in a launcher's Agent section: the seats task.toml names, each open to a pick. */
export function TeamLineup({ lineup, user, endpoints, activeStudioLoads = NO_LOADS, disabled = false }: {
  lineup: Lineup; user: string; endpoints?: readonly ModelEndpoint[];
  /** Self-hosted models being reloaded, which no launch may use meanwhile. */
  activeStudioLoads?: ReadonlySet<string>; disabled?: boolean;
}) {
  const { teams, scope, picked } = lineup;
  const vault = useVault(user, { credentialOptions: true });
  return <section aria-label="Team lineup" className="@container min-w-0 text-xs">
    <fieldset disabled={disabled} className="contents">
      <TeamReadError lineup={lineup} />
      {lineup.reading && <p className="mb-3 text-muted">Reading team workflows…</p>}
      {(teams.length > 1 || lineup.hasOwn) && <div className="mb-3 flex flex-wrap items-end gap-2">
        {teams.length > 1 && <label className="grid min-w-0 gap-1 text-muted">Lineup for
          <select className="input max-w-full" value={scope} onChange={(event) => lineup.setScope(event.target.value)}>
            <option value="">Every team task selected ({teams.length})</option>
            {teams.map(({ task }) => <option key={task.id} value={task.id}>{task.title}</option>)}
          </select>
        </label>}
        {lineup.hasOwn && <Button type="button" size="sm" onClick={lineup.clearOwn}>Use the shared lineup</Button>}
      </div>}
      {picked.length > 0 && <SeatRefusalRead user={user} lineup={lineup} endpoints={endpoints} activeStudioLoads={activeStudioLoads} />}
      {lineup.members.length > 0 && <Editor key={scope} user={user} lineup={lineup} endpoints={endpoints}
        credentialOptions={vault.resources.credentialOptions} vaultError={Boolean(vault.error)} vaultLoading={vault.isLoading} />}
    </fieldset>
  </section>;
}

/** One row per name the selected packages leave open: a saved login, or plain text stored with the run. */
export function TeamNames({ lineup, disabled = false }: { lineup: Lineup; disabled?: boolean }) {
  const note = useId();
  const { openNames: open, logins, names } = lineup;
  if (!open.length) return null;
  return <fieldset disabled={disabled} aria-label="Task settings" className="grid min-w-0 gap-3 text-xs">
    {/* Review finding (an unasked caveat, UI rule 2) shown invalid: this wording was asked for. */}
    <p id={note} className="text-warn">
      Plain values are saved with the run and visible to anyone who can open it. Pick a saved login for a key.
    </p>
    {open.map(({ name, tasks }) => {
      const pick = names.get(name);
      const login = logins.find((item) => loginId(item) === pick?.login);
      return <div key={name} className="grid gap-1">
        <span className="break-all font-mono text-[11px] text-muted">{name}{lineup.teams.length > 1 && ` · for ${tasks.join(", ")}`}</span>
        <div className="flex min-w-0 flex-wrap gap-2">
          <select aria-label={`${name} login`} className="input min-w-0 flex-1" value={login ? loginId(login) : ""}
            onChange={(event) => lineup.setName(name, { ...pick, login: event.target.value })}>
            <option value="">No saved login</option>
            {logins.map((item) => <option key={loginId(item)} value={loginId(item)}>{item.label} · {item.part}</option>)}
          </select>
          {!login && <input aria-label={`${name} value`} aria-describedby={note} className="input min-w-0 flex-1"
            autoComplete="off" value={pick?.value ?? ""} onChange={(event) => lineup.setName(name, { value: event.target.value })} />}
        </div>
      </div>;
    })}
  </fieldset>;
}

/** What each task gives a seat they set up differently, one line per setup. */
function TaskSetups({ setups }: { setups: ReadonlyMap<string, readonly string[]> }) {
  return <>{[...setups].map(([words, titles]) => <span key={words} className="mt-1 block break-words font-mono text-xs text-model">
    {words} <span className="break-words text-faint">{titles.join(", ")}</span>
  </span>)}</>;
}

/** Display the actual selection, or the member's task-defined arguments with the effort the launch found on *key*.
 *  *unnamed*: a pick with no level names none, since the default is not what it runs at. *packaged*: its package starts it. */
function description(member: Seat, pick?: SeatPick, key?: SeatKey, endpoints: readonly ModelEndpoint[] = [], unnamed?: boolean, packaged?: boolean) {
  if (member.cli === "script") return "Fixed script";
  if (pick && "harness" in pick) {
    const served = findSelfHostedModel(endpoints, pick.providerModelId);
    const servedLabel = served && configurationModelLabel("self-hosted", served.model.modelId);
    const effort = pick.options?.reasoning_effort?.toString();
    const level = unnamed && !effort ? null : seatEffortLabel(member.cli, effort);
    return [pick.harness, servedLabel ?? pick.providerModelId, level].filter(Boolean).join(" · ");
  }
  return [member.cli, member.model, authoredEffort(member, key, packaged)].filter(Boolean).join(" · ");
}

/** Use the launch's resolved effort when available, including a CLI default. A package applies the one its entry names. */
function authoredEffort(member: Seat, key?: SeatKey, packaged = false) {
  if (packaged) return seatEffortLabel(member.cli, member.reasoning ?? member.named_reasoning);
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

/** The self-hosted model a pick runs on, by its gateway alias. */
function selfHostedAlias(pick: SeatPick): string | undefined {
  return "harness" in pick && pick.gateway === "litellm" && !pick.credentialId ? pick.providerModelId : undefined;
}

/** A saved key as a seat's line names it. */
function keyName({ label, provider }: { label: string; provider: CredentialProvider }) {
  return `${label} · ${providerLabel(provider)}`;
}

/** The pick of one seat, if it has one. */
function pickOf({ seats }: Choices, name: string): SeatPick | undefined {
  return seats && Object.hasOwn(seats, name) ? seats[name] : undefined;
}

/** What a refusal is kept under: its pick, and in a package its seat, whose package decides too. */
function refusalKey(pick: SeatPick, seat?: Seat): string {
  return JSON.stringify(seat ? [seat, pick] : pick);
}

/** One roster read judges every picked seat, mounted only while a seat has a harness pick.
 *  It hands up Run setup's own refusal of each pick; nothing here is blocked. */
function SeatRefusalRead({ user, lineup, endpoints, activeStudioLoads }: {
  user: string; lineup: Lineup; endpoints?: readonly ModelEndpoint[]; activeStudioLoads: ReadonlySet<string>;
}) {
  const { picked, credentials, endpointsError, judgeAlias, setRefusals, setStudio } = lineup;
  // Review (PR 4521), declined: the open picker's live list is not passed here. Holding it was built and taken out:
  // the held copy outlived its source (a failed refresh, its deadline, a change with the picker closed) and the
  // message went out of date. The launch reads the key's list itself and refuses a model it lacks.
  // Held as text, so the roster is judged again when a pick changes, not on every render.
  const key = JSON.stringify(picked.map(({ pick }) => pick));
  const picks = useMemo(() => JSON.parse(key) as RunTargetSelection[], [key]);
  const plain = picked.filter(({ seat }) => !seat).map(({ pick }) => pick);
  const { roster, refusalFor } = useTargetPick(user, picks, NO_KEY_LISTS, credentials, false, false, false, true);
  // Handed up as text, so the effect runs when a message changes, not when the roster's objects do.
  const read = JSON.stringify(Object.fromEntries(picked.flatMap(({ pick, seat }) => {
    const row = cardRow(roster, pick);
    const refusal = seat ? startShRefusal(row, pick, seat, refusalFor) : refusalFor([pick]);
    const route = !seat && row && ownKeyRoute(row, pick);
    // A cut page proves no absence, so "does not offer" is never said of one.
    const unproven = route && route.catalog.truncated && refusal === routeLacksModelRefusal(row!, pick);
    return refusal && !unproven ? [[refusalKey(pick, seat), refusal]] : [];
  })));
  const studio = JSON.stringify(plain.length ? {
    refusal: studioLoadRefusal(roster, plain, endpoints, activeStudioLoads, endpointsError),
    notices: studioLoadNotices(roster, plain, endpoints, judgeAlias).map(studioLoadNoticeText),
  } satisfies StudioStatus : EMPTY_STUDIO_STATUS);
  useEffect(() => {
    setRefusals(JSON.parse(read) as Refusals);
    return () => setRefusals({});
  }, [setRefusals, read]);
  useEffect(() => {
    setStudio(JSON.parse(studio) as StudioStatus);
    return () => setStudio(EMPTY_STUDIO_STATUS);
  }, [setStudio, studio]);
  return null;
}

/** The seat's line is the launch's reason for refusing it, else Run setup's refusal of its pick.
 *  A pick Run setup asks for a level has no default effort to name. *seat* is a package's. */
function seatLine(refusals: Refusals, pick?: SeatPick, reason?: string | null, seat?: Seat) {
  const own = reason == null && pick ? refusals[refusalKey(pick, seat)] : undefined;
  return { text: reason ?? own, asksLevel: own?.includes(unsetOptionWords(EFFORT_OPTION)) ?? false };
}

/** Keep the whole roster visible while editing just one member. */
function Editor({ user, lineup, endpoints, credentialOptions, vaultError, vaultLoading }: {
  user: string; lineup: Lineup; endpoints?: readonly ModelEndpoint[]; credentialOptions?: readonly CredentialOption[]; vaultError: boolean; vaultLoading: boolean;
}) {
  const { members, choices, refusals, offer, credentials, varied } = lineup;
  const [selected, setSelected] = useState<string>();
  const active = members.find((member) => member.name === selected);
  const seats = choices.seats ?? {};
  const rowId = useId();
  const saved = new Map(credentials?.map((item: Credential) => [item.id, item]));
  const pick = active && pickOf(choices, active.name);
  const known = active && lineup.keys?.[active.name];

  /** Only explicit picks travel with the launch. */
  function edit(name: string, next?: SeatPick) {
    const all = { ...seats, ...(next && { [name]: next }) };
    if (!next) delete all[name];
    lineup.edit(Object.keys(all).length ? { seats: all } : {});
  }

  return <>
    <div className="mb-2 flex items-center justify-between">
      <h4 className="text-sm font-semibold">Team members</h4>
      <span className={caption}>{members.length} seats</span>
    </div>
    <div className={active ? "grid min-w-0 items-start gap-4 @[680px]:grid-cols-[minmax(0,4fr)_minmax(0,5fr)]" : ""}>
      <div className="min-w-0 divide-y divide-border-soft rounded border border-border">
        {members.map((member, index) => {
          const pick = pickOf(choices, member.name);
          const fixed = member.cli === "script";
          const credential = pick?.credentialId ? saved.get(pick.credentialId) : undefined;
          const labelId = rowId + index;
          const refusalId = `${labelId}-refusal`;
          const unavailable = pick?.credentialId && !credential?.usable;
          const key = pick ? undefined : lineup.keys?.[member.name];
          const line = seatLine(refusals, pick, key?.refusal, offer && member);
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
              {!(pick && "harness" in pick) && varied.has(member.name) ? <TaskSetups setups={varied.get(member.name)!} />
                : <span className="mt-1 block break-all font-mono text-xs text-model">
                  {description(member, pick, key, endpoints, line.asksLevel || Boolean(offer), Boolean(offer))}</span>}
              <span id={refusalId}>{line.text ? <span className="mt-1 block break-words text-warn">{line.text}</span> : null}</span>
            </span>
            {!fixed && <span id={labelId} className="grid min-w-0 max-w-[50%] gap-1 text-left">
              <span className={caption}>Credential</span>
              <span className={unavailable ? "break-words text-warn" : "break-words text-accent"}>
                {credential && <>{credential.label} · {providerLabel(credential.provider)}{!credential.usable && " · Unavailable"}</>}
                {!credential && pick?.credentialId && (vaultLoading ? "Loading…" : "Unavailable")}
                {!pick?.credentialId && (key?.label ? keyName(key) : runsOn)} ›
              </span>
            </span>}
          </button>;
        })}
      </div>
      {active && <div className="grid min-w-0 gap-4 rounded border border-border bg-elev/30 p-3 @[680px]:sticky @[680px]:top-3">
        <TeamSeatPicker key={active.name} user={user} credentials={credentials} seat={active}
          defaultDescription={varied.has(active.name) ? <TaskSetups setups={varied.get(active.name)!} />
            : description(active, undefined, known, undefined, undefined, Boolean(offer))}
          effort={authoredEffort(active, pick ? undefined : known, Boolean(offer))} varied={varied.has(active.name)}
          level={offer ? undefined : known?.id ? known.effort : active.reasoning} resolvedId={pick ? undefined : known?.id}
          credentialOptions={credentialOptions}
          endpoints={endpoints} vaultError={vaultError}
          /* A package starts its agents itself, so only the harnesses every roster runs are known to be there. */
          harnesses={offer && lineup.harnesses}
          pick={pick} offer={offer}
          change={(next) => edit(active.name, next)} />
      </div>}
    </div>
  </>;
}
