import type { AgentRosterEntry, Credential } from "@/contracts";
import type { JudgeSourceCatalog } from "@/data/client";
import type { StartEnvOptions } from "@/data/start-env-client";
import type { Choices, Seat, SeatPick } from "@/data/team-plans-client";
import { EFFORT_OPTION } from "@/lib/launch-options";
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

/** A harness without what start.sh never sees: the routes our own gateway serves, and every option but effort. */
export function startShRow(row: AgentRosterEntry): AgentRosterEntry {
  const { modelCatalog, routing, launchOptions } = row;
  return {
    ...row, gatewayModels: undefined, selfHostedModels: undefined, modelRoutes: undefined,
    routing: { ...routing, gatewaySmokeProven: false },
    launchOptions: launchOptions?.filter((option) => option.name === EFFORT_OPTION),
    // Its models stay a list to pick from, on the package's own login.
    modelCatalog: modelCatalog.state === "gateway_proven" ? { ...modelCatalog, state: "credential_derived" } : modelCatalog,
  };
}

/** A pick as start.sh can take it. One on our own gateway is none, and a login that cannot go to the
 *  agent is left out, but one that stopped being usable stays, so its row says so. */
function startShPick(pick: SeatPick, cli: string, logins: AgentLogins, vault?: readonly Credential[]): SeatPick | undefined {
  const { credentialId } = pick;
  const goes = !credentialId || loginGoesTo(logins, credentialId, "harness" in pick ? pick.harness : cli) ||
    !vault?.find((item) => item.id === credentialId)?.usable;
  if (!("harness" in pick)) return goes ? pick : undefined;
  if (pick.gateway || isSelfHostedAlias(pick.providerModelId ?? "")) return undefined;
  const effort = pick.options?.[EFFORT_OPTION];
  return {
    harness: pick.harness,
    ...(pick.providerModelId && { providerModelId: pick.providerModelId }),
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
