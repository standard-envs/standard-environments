import type { AgentCatalogModel, AgentRosterEntry, Credential, RunTargetSelection, VerifierModes } from "@/contracts";
import type { JudgeSourceCatalog } from "@/data/client";
import type { StartEnvOptions } from "@/data/start-env-client";
import type { Choices, Seat, SeatPick } from "@/data/team-plans-client";
import { agentForCredential } from "@/lib/harness-routing";
import { EFFORT_OPTION, launchOptionRefusal, pickedCatalogModel } from "@/lib/launch-options";
import { isSelfHostedAlias } from "@/lib/self-hosted";

type AgentLogins = StartEnvOptions["agent_logins"];
/** What `useJudgeSetup` holds that a start.sh run changes. */
type JudgePick = {
  judgeSources: readonly JudgeSourceCatalog[]; judgeChoices: readonly Credential[];
  judgeBackend: string; judgeCredentialId: string;
  pickJudgeBackend: (backend: string) => void; setJudgeCredentialId: (id: string) => void;
};

/** What one lineup can use across several packages: only what each of them takes, and every name any of them asks for. */
// Review finding (`site_grades` comes from the first package) shown invalid: who grades is asked of each package
// (`startShSiteGrades`) and passed beside this offer, whose own `site_grades` and in-place names nothing reads.
export function sharedOffer(offers: readonly StartEnvOptions[]): StartEnvOptions | undefined {
  const [first, ...rest] = offers;
  if (!first || !rest.length) return first;
  const names = new Map(offers.flatMap((offer) => offer.names).map((row) => [row.name, row]));
  for (const { name, optional } of offers.flatMap((offer) => offer.names)) {
    if (!optional) names.set(name, { name, optional });
  }
  const agentLogins = first.agent_logins.flatMap((login) => {
    const others = rest.map((offer) => offer.agent_logins.find((item) => item.credential_id === login.credential_id));
    const clis = login.clis.filter((cli) => others.every((other) => other?.clis.includes(cli)));
    const gatewayClis = login.gateway_clis?.filter((cli) => others.every((other) => other?.gateway_clis?.includes(cli)));
    return clis.length || gatewayClis?.length ? [{ ...login, clis, gateway_clis: gatewayClis }] : [];
  });
  return {
    ...first,
    names: [...names.values()],
    agent_logins: agentLogins,
    gateway_seats: first.gateway_seats?.filter((name) => rest.every((offer) => offer.gateway_seats?.includes(name))),
    judge_logins: first.judge_logins.filter((login) =>
      rest.every((offer) => offer.judge_logins.some((item) => item.credential_id === login.credential_id))),
    verifier_required_names: [...new Set(offers.flatMap((offer) => offer.verifier_required_names ?? []))],
  };
}

/** Whether start.sh can give a saved login to an agent on *cli*. */
export function loginGoesTo(logins: AgentLogins, credentialId: string, cli?: string): boolean {
  return logins.some((login) => login.credential_id === credentialId && cli !== undefined && login.clis.includes(cli));
}

/** Whether the saved key can fund this named seat through the gateway. */
export function gatewayLoginGoesTo(offer: StartEnvOptions, name: string, credentialId: string, cli: string): boolean {
  return Boolean(offer.gateway_seats?.includes(name) && offer.agent_logins.some((login) =>
    login.credential_id === credentialId && login.gateway_clis?.includes(cli)));
}

/** The effort an agent on its own CLI keeps when none is picked: the package's, unless it goes with the model's name. */
function keptEffort(pick: RunTargetSelection, seat: Seat): string | undefined {
  const inName = !seat.reasoning_in_command && seat.model?.endsWith(`-${seat.reasoning}`);
  return inName && pick.providerModelId ? undefined : seat.reasoning ?? undefined;
}

/** A pick as its agent runs it: an effort left alone on the agent's own CLI is the one it keeps. None is asked of a
 *  *model* that lists no levels, or for a command that never took one. */
function startShRun(pick: RunTargetSelection, seat: Seat, model?: AgentCatalogModel): RunTargetSelection {
  if (pick.options?.[EFFORT_OPTION] !== undefined || !seat.harnesses?.includes(pick.harness)) return pick;
  const takesNone = !seat.reasoning && seat.own_command && !seat.reasoning_in_command;
  if (takesNone || model?.efforts.length === 0) return { ...pick, keepsDefaultEffort: true };
  const kept = keptEffort(pick, seat);
  return kept ? { ...pick, options: { [EFFORT_OPTION]: kept } } : pick;
}

/** The model a pick names, in the list of its login. */
function pickedModel(row: AgentRosterEntry, pick: RunTargetSelection): AgentCatalogModel | undefined {
  return pickedCatalogModel(agentForCredential(row, pick.gateway ? undefined : pick.credentialId), pick, Boolean(pick.gateway));
}

/** A harness with the saved gateway routes and effort choices the package can use. */
export function startShRow(row: AgentRosterEntry, pick?: RunTargetSelection, seat?: Seat, offer?: StartEnvOptions): AgentRosterEntry {
  const { modelCatalog, routing, launchOptions } = row;
  const effort = launchOptions?.filter((option) => option.name === EFFORT_OPTION);
  const modelRoutes = row.modelRoutes?.filter(({ credentialId }) => credentialId && (
    offer && seat ? gatewayLoginGoesTo(offer, seat.name, credentialId, row.name)
      : pick?.gateway && pick.credentialId === credentialId
  ));
  const shown = {
    ...row, gatewayModels: undefined, selfHostedModels: undefined, modelRoutes,
    routing: { ...routing, gatewaySmokeProven: false }, launchOptions: effort,
    // Our gateway's own list says nothing of what the package's login serves.
    modelCatalog: modelCatalog.state === "gateway_proven" ? { state: "unknown" as const, choices: [] } : modelCatalog,
  };
  if (!pick) return shown;
  const model = pickedModel(shown, pick);
  const login = row.credentialChoices?.find((choice) => choice.credentialId === pick.credentialId);
  // A level must be both the CLI's and, where the model lists any or its login is a proxy, the model's.
  if (login && (login.kind === "api_proxy" || model?.efforts.length)) {
    const own = effort?.find((option) => option.choices.length)?.choices;
    const models = login.modelCatalog.models?.map((item) =>
      own ? { ...item, efforts: item.efforts.filter((level) => own.includes(level)) } : item);
    shown.launchOptions = effort?.map((option) => ({ ...option, catalogField: "efforts" }));
    shown.credentialChoices = row.credentialChoices?.map((choice) =>
      choice === login ? { ...choice, modelCatalog: { ...choice.modelCatalog, models } } : choice);
  }
  if (!seat) return shown;
  const unpicked = { ...pick, options: undefined };
  const kept = keptEffort(unpicked, seat);
  const named = kept ?? (seat.harnesses?.includes(pick.harness) && !seat.reasoning ? seat.named_reasoning : undefined);
  const unset = startShRun(unpicked, seat, model) !== unpicked
    ? named ? `Task default (${named})` : "Task default"
    : pick.credentialId ? undefined : "Harness default";
  return unset ? { ...shown, launchOptions: shown.launchOptions?.map((option) => ({ ...option, required: false, unset })) } : shown;
}

/** Why the site would refuse an agent's pick, asked as it asks: the pick as it stands, and where that is refused, as its
 *  agent runs it. *refusalFor* is Run setup's own answer, which knows only the levels of the CLI. */
export function startShRefusal(
  row: AgentRosterEntry | undefined, pick: RunTargetSelection, seat: Seat, refusalFor: (targets: RunTargetSelection[]) => string | null,
): string | null {
  const agent = row && agentForCredential(startShRow(row, pick), pick.gateway ? undefined : pick.credentialId);
  const model = agent && pickedModel(agent, pick);
  /** What the site answers to one target. */
  const ask = (target: RunTargetSelection) => refusalFor([target]) ?? (agent ? launchOptionRefusal(agent, target, model) : null);
  const refusal = ask(pick);
  const run = startShRun(pick, seat, row && pickedModel(row, pick));
  return refusal && run !== pick ? ask(run) : refusal;
}

/** A pick as start.sh can take it. One on our own gateway is none, and a login that cannot go to the
 *  agent is left out, but one that stopped being usable stays, so its row says so. */
function startShPick(pick: SeatPick, seat: Seat, offer: StartEnvOptions, vault?: readonly Credential[]): SeatPick | undefined {
  const { credentialId } = pick;
  const cli = "harness" in pick ? pick.harness : seat.cli;
  const gateway = credentialId && gatewayLoginGoesTo(offer, seat.name, credentialId, cli);
  const stale = credentialId && !vault?.find((item) => item.id === credentialId)?.usable;
  const goes = !credentialId || loginGoesTo(offer.agent_logins, credentialId, cli) || stale;
  if (!("harness" in pick)) return goes || gateway ? pick : undefined;
  const holdsGateway = gateway || (stale && offer.gateway_seats?.includes(seat.name));
  if (isSelfHostedAlias(pick.providerModelId ?? "") || (pick.gateway && !holdsGateway)) return undefined;
  const effort = pick.options?.[EFFORT_OPTION];
  return {
    harness: pick.harness,
    ...(pick.providerModelId && { providerModelId: pick.providerModelId }),
    ...(pick.modelFreshness && { modelFreshness: pick.modelFreshness }),
    ...(credentialId && (goes || (gateway && pick.gateway)) && { credentialId, credentialSource: pick.credentialSource }),
    ...(pick.gateway && { gateway: pick.gateway, gatewayCatalogModel: pick.gatewayCatalogModel }),
    ...(effort !== undefined && { options: { [EFFORT_OPTION]: effort } }),
  };
}

/** A team's picks as start.sh can take them; an agent left with none keeps what its package says. */
export function startShChoices(
  { seats = {} }: Choices, members: readonly Seat[], offer: StartEnvOptions, vault?: readonly Credential[],
): Choices {
  const kept = members.flatMap((seat) => {
    const pick = Object.hasOwn(seats, seat.name) && startShPick(seats[seat.name], seat, offer, vault);
    return pick ? [[seat.name, pick] as const] : [];
  });
  return kept.length ? { seats: Object.fromEntries(kept) } : {};
}

/** The picks held for both modes after an edit of those shown: an agent the edit left alone keeps its own, whole. */
export function editedChoices(held: Choices, shown: Choices, next: Choices): Choices {
  const [seats, before, after] = [held, shown, next].map((choices) => new Map(Object.entries(choices.seats ?? {})));
  for (const name of [...before!.keys(), ...after!.keys()]) {
    const pick = after!.get(name);
    if (pick === before!.get(name)) continue;
    if (pick) seats!.set(name, pick);
    else seats!.delete(name);
  }
  return seats!.size ? { seats: Object.fromEntries(seats!) } : {};
}

/** Whether a package's own grader can call this judge: our gateway makes its key per job for our runner alone.
 *  Such a judge needs no saved login, or its route is wrapped in the gateway's own prefix. */
function graderCanCall(source: JudgeSourceCatalog): boolean {
  return source.credentialRequired && !source.judgeRoutePrefix?.includes("/");
}

/** Whether a task's verifier mode allows separated platform grading (no `[[steps]]`). */
export function siteCanGrade(modes?: VerifierModes | null): boolean {
  return modes?.task === "separate" && !modes.steps.length;
}

/** Whether the site grades this start.sh run: server admission, verifier mode, and no
 *  filled `.env` or unmet `[verifier.env]` need forcing script grading. */
export function startShSiteGrades(
  offer: StartEnvOptions,
  modes: VerifierModes | null | undefined,
  filledNames: ReadonlySet<string>,
  suppliedJudgeNames?: ReadonlySet<string>,
): boolean {
  if (!offer.site_grades || !siteCanGrade(modes)) return false;
  const inPlace = new Set(offer.verifier_in_place_names ?? []);
  const prefix = offer.judge_env_prefix ?? "";
  for (const name of filledNames) {
    if (suppliedJudgeNames?.has(name)) continue;
    if (inPlace.has(name) || (prefix && name.startsWith(prefix))) return false;
  }
  const required = offer.verifier_required_names ?? [];
  if (suppliedJudgeNames?.size && required.some((name) => !suppliedJudgeNames.has(name))) {
    return false;
  }
  return true;
}

/** Whether leaving judge unset falls back to script grading (`!siteGrades` or required verifier selectors). */
export function startShUnsetTaskDefault(offer: StartEnvOptions, siteGrades: boolean): boolean {
  return !siteGrades || (offer.verifier_required_names?.length ?? 0) > 0;
}

/** The judge picker of a start.sh run. Where the site grades it is the ordinary one, less the judges that take no login.
 *  Else it holds the judges its grader can call and the logins its network reaches, none picked by itself. */
export function startShJudge<Judge extends JudgePick>(judge: Judge, startSh?: { offer: StartEnvOptions; siteGrades: boolean }): Judge {
  if (!startSh) return judge;
  const { offer, siteGrades } = startSh;
  const judgeSources = judge.judgeSources.filter(siteGrades ? (source) => source.credentialRequired : graderCanCall);
  const judgeBackend = judgeSources.some(({ id }) => id === judge.judgeBackend) ? judge.judgeBackend : "";
  if (siteGrades) return { ...judge, judgeSources, judgeBackend };
  const judgeChoices = judge.judgeChoices.filter(({ id }) => offer.judge_logins.some((login) => login.credential_id === id));
  return {
    ...judge, judgeSources, judgeChoices, judgeBackend,
    judgeCredentialId: judgeBackend && judgeChoices.some(({ id }) => id === judge.judgeCredentialId) ? judge.judgeCredentialId : "",
    /** Pick a judge without the login an ordinary run would fill in. */
    pickJudgeBackend: (backend: string) => {
      judge.pickJudgeBackend(backend);
      judge.setJudgeCredentialId("");
    },
  };
}

/** The `.env` names the judge picker fills, which the names form then leaves out. */
export function judgeNames(sources: readonly JudgeSourceCatalog[], offer: StartEnvOptions): ReadonlySet<string> {
  return new Set([
    "REWARDKIT_JUDGE", "REWARDKIT_MODEL", ...sources.flatMap((source) => source.effortSelector ?? []),
    ...(offer.judge_logins ?? []).flatMap((login) => Object.keys(login.env)),
  ]);
}
