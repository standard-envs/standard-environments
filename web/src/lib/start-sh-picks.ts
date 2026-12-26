import type { AgentCatalogModel, AgentRosterEntry, Credential, RunTargetSelection } from "@/contracts";
import type { JudgeSourceCatalog } from "@/data/client";
import type { StartEnvOptions } from "@/data/start-env-client";
import type { Choices, Seat, SeatPick } from "@/data/team-plans-client";
import { agentForCredential, isByokRoute } from "@/lib/harness-routing";
import { EFFORT_OPTION, launchOptionRefusal, pickedCatalogModel } from "@/lib/launch-options";
import { isSelfHostedAlias } from "@/lib/self-hosted";

type AgentLogins = StartEnvOptions["agent_logins"];
/** What `useJudgeSetup` holds that a start.sh run changes. */
type JudgePick = {
  judgeSources: readonly JudgeSourceCatalog[]; judgeChoices: readonly Credential[];
  judgeBackend: string; judgeCredentialId: string;
  pickJudgeBackend: (backend: string) => void; setJudgeCredentialId: (id: string) => void;
};

/** Whether start.sh can give a saved login to an agent on *cli*. */
export function loginGoesTo(logins: AgentLogins, credentialId: string, cli?: string): boolean {
  return logins.some((login) => login.credential_id === credentialId && cli !== undefined && login.clis.includes(cli));
}

/** Whether an agent runs its pick at no effort, whatever the model lists: its CLI has no name with a level of it,
 *  and its own command no other place for one. */
function takesNoEffort(logins: AgentLogins, pick: RunTargetSelection, seat: Seat): boolean {
  if (seat.harnesses?.includes(pick.harness) && seat.reasoning_in_command) return false;
  const login = logins.find((each) => each.credential_id === pick.credentialId);
  return Boolean(login?.no_effort?.[pick.harness]?.includes(pick.providerModelId ?? ""));
}

/** The effort an agent on its own CLI keeps when none is picked: the package's, unless it goes with the model's name. */
function keptEffort(pick: RunTargetSelection, seat: Seat): string | undefined {
  const inName = !seat.reasoning_in_command && seat.model?.endsWith(`-${seat.reasoning}`);
  return inName && pick.providerModelId ? undefined : seat.reasoning ?? undefined;
}

/** A pick as its agent runs it: an effort left alone on the agent's own CLI is the one it keeps. None is asked of a
 *  *model* that lists no levels, for a command that never took one, or of a *bare* pick, which runs at none. */
function startShRun(pick: RunTargetSelection, seat: Seat, model?: AgentCatalogModel, bare = false): RunTargetSelection {
  if (pick.options?.[EFFORT_OPTION] !== undefined) return pick;
  if (bare) return { ...pick, keepsDefaultEffort: true };
  if (!seat.harnesses?.includes(pick.harness)) return pick;
  const takesNone = !seat.reasoning && seat.own_command && !seat.reasoning_in_command;
  if (takesNone || model?.efforts.length === 0) return { ...pick, keepsDefaultEffort: true };
  const kept = keptEffort(pick, seat);
  return kept ? { ...pick, options: { [EFFORT_OPTION]: kept } } : pick;
}

/** The model a pick names, in the list of its login. */
function pickedModel(row: AgentRosterEntry, pick: RunTargetSelection): AgentCatalogModel | undefined {
  return pickedCatalogModel(agentForCredential(row, pick.credentialId), pick, Boolean(pick.gateway));
}

/** A harness without what start.sh never sees: the models only our own gateway serves, the keys that cannot go to it,
 *  and every option but effort. The effort list of a *pick* on it holds what the site takes, and says what the *seat*
 *  runs at while none is picked. */
export function startShRow(row: AgentRosterEntry, logins: AgentLogins, pick?: RunTargetSelection, seat?: Seat): AgentRosterEntry {
  const { modelCatalog, routing, launchOptions } = row;
  const effort = launchOptions?.filter((option) => option.name === EFFORT_OPTION);
  const shown = {
    ...row, gatewayModels: undefined, selfHostedModels: undefined,
    modelRoutes: row.modelRoutes?.filter((route) => isByokRoute(route) && loginGoesTo(logins, route.credentialId, row.name)),
    routing: { ...routing, gatewaySmokeProven: false }, launchOptions: effort,
    // Our gateway's own list says nothing of what the package's login serves.
    modelCatalog: modelCatalog.state === "gateway_proven" ? { state: "unknown" as const, choices: [] } : modelCatalog,
  };
  if (!pick) return shown;
  const model = pickedModel(shown, pick);
  const login = row.credentialChoices?.find((choice) => choice.credentialId === pick.credentialId);
  const bare = Boolean(seat && takesNoEffort(logins, pick, seat));
  // A level must be both the CLI's and, where the model lists any or its login is a proxy, the model's.
  if (login && (login.kind === "api_proxy" || model?.efforts.length)) {
    const own = bare ? [] : effort?.find((option) => option.choices.length)?.choices;
    const models = login.modelCatalog.models?.map((item) =>
      own ? { ...item, efforts: item.efforts.filter((level) => own.includes(level)) } : item);
    shown.launchOptions = effort?.map((option) => ({ ...option, catalogField: "efforts" }));
    shown.credentialChoices = row.credentialChoices?.map((choice) =>
      choice === login ? { ...choice, modelCatalog: { ...choice.modelCatalog, models } } : choice);
  }
  if (!seat) return shown;
  const unpicked = { ...pick, options: undefined };
  const kept = bare ? undefined : keptEffort(unpicked, seat);
  const unset = startShRun(unpicked, seat, model, bare) !== unpicked
    ? kept ? `Task default (${kept})` : "Task default"
    : pick.credentialId ? undefined : "Harness default";
  return unset ? { ...shown, launchOptions: shown.launchOptions?.map((option) => ({ ...option, required: false, unset })) } : shown;
}

/** Why the site would refuse an agent's pick, asked as it asks: the pick as it stands, and where that is refused, as its
 *  agent runs it. *refusalFor* is Run setup's own answer, which knows only the levels of the CLI. */
export function startShRefusal(
  row: AgentRosterEntry | undefined, pick: RunTargetSelection, seat: Seat, logins: AgentLogins,
  refusalFor: (targets: RunTargetSelection[]) => string | null,
): string | null {
  const agent = row && agentForCredential(startShRow(row, logins, pick), pick.credentialId);
  const bare = takesNoEffort(logins, pick, seat);
  const listed = agent && pickedModel(agent, pick);
  const model = listed && bare ? { ...listed, efforts: [] } : listed;
  /** What the site answers to one target. */
  const ask = (target: RunTargetSelection) => refusalFor([target]) ?? (agent ? launchOptionRefusal(agent, target, model) : null);
  const refusal = ask(pick);
  const run = startShRun(pick, seat, row && pickedModel(row, pick), bare);
  return refusal && run !== pick ? ask(run) : refusal;
}

/** A pick as start.sh can take it. A model only our own gateway serves is none, and a login that cannot go to the
 *  agent is left out, with the model only it serves, but one that stopped being usable stays, so its row says so. */
function startShPick(pick: SeatPick, cli: string, logins: AgentLogins, vault?: readonly Credential[]): SeatPick | undefined {
  const { credentialId } = pick;
  const goes = !credentialId || loginGoesTo(logins, credentialId, "harness" in pick ? pick.harness : cli) ||
    !vault?.find((item) => item.id === credentialId)?.usable;
  if (!("harness" in pick)) return goes ? pick : undefined;
  if ((pick.gateway && !(credentialId && goes)) || isSelfHostedAlias(pick.providerModelId ?? "")) return undefined;
  const effort = pick.options?.[EFFORT_OPTION];
  return {
    harness: pick.harness,
    ...(pick.providerModelId && { providerModelId: pick.providerModelId }),
    ...(pick.gateway && { gateway: pick.gateway }),
    ...(pick.modelFreshness && { modelFreshness: pick.modelFreshness }),
    ...(credentialId && goes && { credentialId, credentialSource: pick.credentialSource }),
    ...(effort !== undefined && { options: { [EFFORT_OPTION]: effort } }),
  };
}

/** A team's picks as start.sh can take them; an agent left with none keeps what its package says. */
export function startShChoices(
  { seats = {} }: Choices, members: readonly Seat[], logins: AgentLogins, vault?: readonly Credential[],
): Choices {
  const kept = members.flatMap(({ name, cli }) => {
    const pick = Object.hasOwn(seats, name) && startShPick(seats[name], cli, logins, vault);
    return pick ? [[name, pick] as const] : [];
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

/** The judge picker of a start.sh run: the judges its grader can call, the logins its network reaches, none picked by itself. */
export function startShJudge<Judge extends JudgePick>(judge: Judge, offer?: StartEnvOptions): Judge {
  if (!offer) return judge;
  const judgeSources = judge.judgeSources.filter(graderCanCall);
  const judgeChoices = judge.judgeChoices.filter(({ id }) => offer.judge_logins.some((login) => login.credential_id === id));
  const judgeBackend = judgeSources.some(({ id }) => id === judge.judgeBackend) ? judge.judgeBackend : "";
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
    ...offer.judge_logins.flatMap((login) => Object.keys(login.env)),
  ]);
}
