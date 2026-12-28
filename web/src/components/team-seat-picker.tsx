"use client";

import Link from "next/link";
import { useMemo, useState } from "react";

import { settingsSectionHref } from "@/app/(app)/settings/settings-sections";
import { AgentSelector } from "@/components/agent-selector";
import { Button } from "@/components/ui/button";
import type { Credential, CredentialOption, ModelEndpoint } from "@/contracts";
import { useAgentCatalog } from "@/data/agent-catalog-hooks";
import { usePickerRoster } from "@/data/hooks";
import type { StartEnvOptions } from "@/data/start-env-client";
import type { Seat, SeatPick } from "@/data/team-plans-client";
import { isModelSeatCredential, KIND_LABEL, providerLabel } from "@/lib/credential-catalog";
import { selectorVerdictsWithCatalog } from "@/lib/harness-routing";
import { cardRowKey } from "@/lib/harness-versions";
import { gatewayLoginGoesTo, loginGoesTo, startShRow } from "@/lib/start-sh-picks";

/** Offer one ordinary harness card or a credential for the authored command. */
export function TeamSeatPicker({ user, credentials: saved, credentialOptions, endpoints, vaultError, pick, change,
  seat, defaultDescription, effort, resolvedId, offer, harnesses }: {
  seat: Seat; defaultDescription: string; effort?: string; resolvedId?: string | null; offer?: StartEnvOptions;
  /** The only harnesses to offer; every one when absent. */
  harnesses?: readonly string[];
  credentials?: readonly Credential[]; credentialOptions?: readonly CredentialOption[];
  endpoints?: readonly ModelEndpoint[]; vaultError: boolean;
  user: string; pick?: SeatPick; change: (next?: SeatPick) => void;
}) {
  const [browsing, setBrowsing] = useState(false);
  const targets = useMemo(() => pick && "harness" in pick ? [pick] : [], [pick]);
  const authored = !browsing && !targets.length;
  const credentialId = pick?.credentialId ?? resolvedId ?? "";
  const agents = usePickerRoster(user, targets);
  const catalog = useAgentCatalog(user);
  const options = selectorVerdictsWithCatalog(agents, catalog.data?.items).filter(({ name }) => !harnesses || harnesses.includes(name));
  const credentials = offer
    ? saved?.filter(({ id }) => loginGoesTo(offer.agent_logins, id, authored ? seat.cli : targets[0]?.harness) ||
      (authored && gatewayLoginGoesTo(offer, seat.name, id, seat.cli)))
    : saved?.filter((credential) => isModelSeatCredential(credential, credentialOptions));
  const rows = useMemo(() => offer ? new Map([...agents.rows].map(([key, row]) => {
    const own = targets.find((target) => cardRowKey(target) === key);
    return [key, startShRow(row, own, seat, offer)];
  })) : agents.rows, [agents.rows, seat, offer, targets]);
  /** A harness read in full, as start.sh can use it. */
  const load: typeof agents.loadAgentModels = async (...args) => startShRow(await agents.loadAgentModels(...args), undefined, seat, offer);
  /** The same for one already read. */
  const held: typeof agents.heldAgentModels = (...args) => {
    const row = agents.heldAgentModels(...args);
    return row && startShRow(row, undefined, seat, offer);
  };
  /** A route uses the task login until the user picks a credential. */
  function chooseTarget(target?: SeatPick) {
    setBrowsing(false);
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
          {[[seat.harnesses?.length ? "Harness" : "CLI", seat.harnesses?.[0] ?? seat.cli],
            ["Model", seat.model], ["Reasoning effort", effort]].map(([label, value]) =>
            <label key={label} className="grid min-w-0 gap-1">
              <span className="font-medium text-text">{label}</span>
              <input readOnly className="input h-8 min-w-0 w-full text-xs text-model" value={value ?? "—"} />
            </label>)}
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
          unreadable={agents.unreadable} targets={targets} onTargetsChange={(next) => chooseTarget(next[0])}
          isLoading={agents.isPending} devUserId={user} credentials={credentials} endpoints={endpoints}
          maxTargets={1} offerCompaction={false} unpickedLogin={offer ? "Task default" : undefined}
          onLoadAgentModels={offer ? load : agents.loadAgentModels}
          heldAgentModels={offer ? held : agents.heldAgentModels} />
        {browsing && <Button type="button" size="sm" className="justify-self-start"
          onClick={() => setBrowsing(false)}>Keep task harness</Button>}
      </>}
    </div>
  </div>;
}
