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
import { loginGoesTo, startShRow } from "@/lib/start-sh-picks";

/** Offer one ordinary harness card or a credential for the authored command. */
export function TeamSeatPicker({ user, credentials: saved, credentialOptions, endpoints, vaultError, pick, change, startSh }: {
  /** A start.sh run: this agent as its package starts it, and the agents each login can go to. */
  startSh?: { seat: Seat; logins: StartEnvOptions["agent_logins"] };
  credentials?: readonly Credential[]; credentialOptions?: readonly CredentialOption[];
  endpoints?: readonly ModelEndpoint[]; vaultError: boolean;
  user: string; pick?: SeatPick; change: (next?: SeatPick) => void;
}) {
  const [keepingTask, setKeepingTask] = useState(false);
  const authored = pick ? !("harness" in pick) : keepingTask;
  const targets = useMemo(() => pick && "harness" in pick ? [pick] : [], [pick]);
  const agents = usePickerRoster(user, targets);
  const catalog = useAgentCatalog(user);
  const options = selectorVerdictsWithCatalog(agents, catalog.data?.items);
  const credentials = startSh
    ? saved?.filter(({ id }) => loginGoesTo(startSh.logins, id, authored ? startSh.seat.cli : targets[0]?.harness))
    : saved?.filter((credential) => isModelSeatCredential(credential, credentialOptions));
  const strips = Boolean(startSh);
  const seat = startSh?.seat;
  const rows = useMemo(() => seat ? new Map([...agents.rows].map(([key, row]) => {
    const own = targets.find((target) => cardRowKey(target) === key);
    return [key, startShRow(row, own, seat)];
  })) : agents.rows, [agents.rows, seat, targets]);
  /** A harness read in full, as start.sh can use it. */
  const load: typeof agents.loadAgentModels = async (...args) => startShRow(await agents.loadAgentModels(...args));
  /** The same for one already read. */
  const held: typeof agents.heldAgentModels = (...args) => {
    const row = agents.heldAgentModels(...args);
    return row && startShRow(row);
  };

  return <div className="@container min-w-0">
    <div className="grid min-w-0 gap-3">
      {authored ? <div className="grid min-w-0 gap-2">
        <Button type="button" size="sm" className="justify-self-start" onClick={() => {
          setKeepingTask(false);
          if (pick) change();
        }}>Choose another harness</Button>
        <label className="grid min-w-0 gap-1">
          <span className="text-xs font-medium text-text">Credential</span>
          <select aria-label="Credential" className="input h-8 min-w-0 w-full text-xs"
            value={pick?.credentialId ?? ""} disabled={!credentials}
            onChange={(event) => {
              setKeepingTask(!event.target.value);
              change(event.target.value ? { credentialId: event.target.value } : undefined);
            }}>
            <option value="">Task default</option>
            {pick?.credentialId && !credentials?.some((item) => item.id === pick.credentialId) &&
              <option value={pick.credentialId} disabled>{credentials || vaultError ? "Credential unavailable" : "Loading…"}</option>}
            {credentials?.map((credential) => <option key={credential.id} value={credential.id} disabled={!credential.usable}>
              {credential.label} · {providerLabel(credential.provider)} · {KIND_LABEL[credential.kind]}{!credential.usable && " · Unavailable"}
            </option>)}
          </select>
        </label>
        {vaultError && <span role="alert" className="text-err">Could not load credentials.</span>}
        {!vaultError && credentials && !credentials.some((item) => item.usable) &&
          <Link className="text-accent hover:underline" href={settingsSectionHref("credentials")}>Add a credential</Link>}
      </div> : <>
        <AgentSelector agents={options} rows={rows} rowErrors={agents.rowErrors}
          unreadable={agents.unreadable} targets={targets} onTargetsChange={(next) => change(next[0])}
          isLoading={agents.isPending} devUserId={user} credentials={credentials} endpoints={endpoints}
          maxTargets={1} offerCompaction={false} unpickedLogin={strips ? "Task default" : undefined}
          onLoadAgentModels={strips ? load : agents.loadAgentModels}
          heldAgentModels={strips ? held : agents.heldAgentModels} />
        {!pick && <Button type="button" size="sm" className="justify-self-start"
          onClick={() => setKeepingTask(true)}>Keep task harness</Button>}
      </>}
    </div>
  </div>;
}
