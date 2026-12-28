"use client";

import Link from "next/link";
import { useCallback, useMemo, useState, type ReactNode } from "react";

import { settingsSectionHref } from "@/app/(app)/settings/settings-sections";
import { AgentSelector } from "@/components/agent-selector";
import { Button } from "@/components/ui/button";
import type { AgentRosterEntry, Credential, CredentialOption, ModelEndpoint, RunTargetSelection } from "@/contracts";
import { useAgentCatalog } from "@/data/agent-catalog-hooks";
import { usePickerRoster } from "@/data/hooks";
import type { StartEnvOptions } from "@/data/start-env-client";
import type { Seat, SeatPick } from "@/data/team-plans-client";
import { isModelSeatCredential, KIND_LABEL, providerLabel } from "@/lib/credential-catalog";
import { selectorVerdictsWithCatalog, withNamedProxies } from "@/lib/harness-routing";
import { cardRowKey } from "@/lib/harness-versions";
import { EFFORT_OPTION } from "@/lib/launch-options";
import { gatewayLoginGoesTo, loginGoesTo, startShRow } from "@/lib/start-sh-picks";

/** Whether two targets run the same thing, every launch option included. */
function sameSetup(a: RunTargetSelection, b: RunTargetSelection) {
  const [one, other] = [a.options ?? {}, b.options ?? {}];
  return a.harness === b.harness && a.providerModelId === b.providerModelId && a.credentialId === b.credentialId &&
    a.gateway === b.gateway && [...Object.keys(one), ...Object.keys(other)].every((name) => one[name] === other[name]);
}

/** What an unpicked seat says while several tasks are selected: it names no task's setup, even where they agree,
 *  as an ordinary benchmark names none. */
export const BY_TASK = "Set by each task";

/** The ordinary harness card, filled with what the task gives the seat, or a credential for a CLI no harness runs. */
export function TeamSeatPicker({ user, credentials: saved, credentialOptions, endpoints, vaultError, pick, change,
  seat, defaultDescription, effort, level, varied = false, resolvedId, offer, harnesses }: {
  seat: Seat; defaultDescription: ReactNode; effort?: string; resolvedId?: string | null; offer?: StartEnvOptions;
  /** The effort the task's own command runs at, where the site starts it. */
  level?: string | null;
  /** Several tasks are selected, so the card opens on none of their setups. */
  varied?: boolean;
  /** The only harnesses to offer; every one when absent. */
  harnesses?: readonly string[];
  credentials?: readonly Credential[]; credentialOptions?: readonly CredentialOption[];
  endpoints?: readonly ModelEndpoint[]; vaultError: boolean;
  user: string; pick?: SeatPick; change: (next?: SeatPick) => void;
}) {
  const [browsing, setBrowsing] = useState(false);
  const credentialId = pick?.credentialId ?? resolvedId ?? "";
  const picked = pick && "harness" in pick ? pick : undefined;
  const own = seat.harnesses?.[0];
  const source = saved?.find(({ id }) => id === credentialId)?.credentialSource;
  // What runs while no harness is picked. It becomes a pick only once the person changes it.
  const suggestion = useMemo((): RunTargetSelection | undefined => picked || !own ? undefined : {
    harness: own,
    ...(!varied && seat.model && { providerModelId: seat.model }),
    ...(credentialId && { credentialId, credentialSource: source }),
    ...(!varied && level && { options: { [EFFORT_OPTION]: level } }),
  }, [picked, own, varied, seat.model, credentialId, source, level]);
  const wanted = useMemo(() => picked ? [picked] : suggestion ? [suggestion] : [], [picked, suggestion]);
  const agents = usePickerRoster(user, wanted);
  const catalog = useAgentCatalog(user);
  const options = selectorVerdictsWithCatalog(agents, catalog.data?.items).filter(({ name }) => !harnesses || harnesses.includes(name))
    // The list judges a harness by the logins every form offers; the package may take another for it.
    .map((verdict) => verdict.state === "unavailable" && offer?.agent_logins.some(({ clis }) => clis.includes(verdict.name))
      ? { ...verdict, state: "available" as const, reason: undefined } : verdict);
  const opens = suggestion && (agents.isPending || options.some(({ name }) => name === own));
  const row = own ? agents.rows.get(cardRowKey({ harness: own })) : undefined;
  // A key the harness takes only through the gateway shows as that route, as a pick of it would.
  const viaGateway = Boolean(credentialId && row?.modelRoutes?.some((route) => route.credentialId === credentialId) &&
    ![...(row.credentialChoices ?? []), ...(row.namedProxies ?? [])].some((choice) => choice.credentialId === credentialId));
  const targets = useMemo((): readonly RunTargetSelection[] => {
    if (picked) return [picked];
    if (!opens || !suggestion) return [];
    return [viaGateway ? { ...suggestion, gateway: "litellm" } : suggestion];
  }, [picked, opens, suggestion, viaGateway]);
  const authored = !browsing && !targets.length;
  const credentials = offer
    ? saved?.filter(({ id }) => loginGoesTo(offer.agent_logins, id, authored ? seat.cli : targets[0]?.harness) ||
      (authored && gatewayLoginGoesTo(offer, seat.name, id, seat.cli)))
    : saved?.filter((credential) => isModelSeatCredential(credential, credentialOptions));
  /** A harness as this seat can use it, and a package's as its start.sh can. */
  const asSeat = useCallback((row: AgentRosterEntry, target?: RunTargetSelection) =>
    offer ? startShRow(withNamedProxies(row), target, seat, offer) : withNamedProxies(row), [offer, seat]);
  const rows = useMemo(() => new Map([...agents.rows].map(([key, row]) =>
    [key, asSeat(row, targets.find((target) => cardRowKey(target) === key))])), [agents.rows, asSeat, targets]);
  /** A harness read in full. */
  const load: typeof agents.loadAgentModels = async (...args) => asSeat(await agents.loadAgentModels(...args));
  /** One already read. */
  const held: typeof agents.heldAgentModels = (...args) => {
    const row = agents.heldAgentModels(...args);
    return row && asSeat(row);
  };
  /** A route uses the task login until the user picks a credential. *switched*: only the login was changed. */
  function chooseTarget(target?: SeatPick, switched = false) {
    setBrowsing(false);
    // Choosing again what the card already shows picks nothing.
    if (opens && target && "harness" in target && sameSetup(target, targets[0]!)) return;
    // Another login alone keeps the model each task gives a seat they set up differently.
    if (varied && opens && target && "harness" in target && target.harness === own &&
      (switched || (credentialId && !target.credentialId))) {
      change(target.credentialId ? { credentialId: target.credentialId } : undefined);
      return;
    }
    if (offer && target && "harness" in target && target.gateway && !target.credentialId) {
      change({ harness: target.harness });
      return;
    }
    change(target);
  }

  return <div className="@container min-w-0">
    <div className="grid min-w-0 gap-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="break-all text-sm font-semibold">{seat.name}</h4>
        <Button size="sm" type="button" disabled={!pick} onClick={() => chooseTarget()}>Use task default</Button>
      </div>
      <div className="break-all font-mono text-xs text-muted">Task default · {defaultDescription}</div>
      {authored ? <div className="grid min-w-0 gap-2">
        <div className="grid min-w-0 gap-2 @md:grid-cols-3">
          {[[own ? "Harness" : "CLI", own ?? seat.cli], ["Model", varied ? BY_TASK : seat.model],
            ["Reasoning effort", varied ? BY_TASK : effort]].flatMap(([label, value]) => value ?
            <label key={label} className="grid min-w-0 gap-1">
              <span className="font-medium text-text">{label}</span>
              <input readOnly className="input h-8 min-w-0 w-full text-xs text-model" value={value} />
            </label> : [])}
        </div>
        <label className="grid min-w-0 gap-1">
          <span className="text-xs font-medium text-text">Credential</span>
          <select aria-label="Credential" className="input h-8 min-w-0 w-full text-xs"
            value={credentialId} disabled={!credentials}
            onChange={(event) => change(event.target.value ? { credentialId: event.target.value } : undefined)}>
            <option value="">Task default</option>
            {credentialId && !credentials?.some((item) => item.id === credentialId) &&
              <option value={credentialId} disabled>{credentials || vaultError ? "Credential unavailable" : "Loading…"}</option>}
            {credentials?.map((credential) => <option key={credential.id} value={credential.id} disabled={!credential.usable}>
              {credential.label} · {providerLabel(credential.provider)} · {KIND_LABEL[credential.kind]}{!credential.usable && " · Unavailable"}
            </option>)}
          </select>
        </label>
        {vaultError && <span role="alert" className="text-err">Could not load credentials.</span>}
        {!vaultError && credentials && !credentials.some((item) => item.usable) &&
          <Link className="text-accent hover:underline" href={settingsSectionHref("credentials")}>Add a credential</Link>}
        <Button type="button" size="sm" className="justify-self-start"
          onClick={() => setBrowsing(true)}>Change harness or model</Button>
      </div> : <>
        <AgentSelector agents={options} rows={rows} rowErrors={agents.rowErrors}
          unreadable={agents.unreadable} targets={targets}
          onTargetsChange={(next, keysChosen) => chooseTarget(next[0], keysChosen !== undefined)}
          isLoading={agents.isPending} devUserId={user} credentials={credentials} endpoints={endpoints}
          maxTargets={1} offerCompaction={false} unpickedLogin={offer ? "Task default" : undefined} suggested={Boolean(opens)}
          onLoadAgentModels={load} heldAgentModels={held} />
        {browsing && <Button type="button" size="sm" className="justify-self-start"
          onClick={() => setBrowsing(false)}>Keep task harness</Button>}
      </>}
    </div>
  </div>;
}
