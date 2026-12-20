"use client";

import Link from "next/link";
import { useMemo } from "react";

import { settingsSectionHref } from "@/app/(app)/settings/settings-sections";
import { AgentSelector } from "@/components/agent-selector";
import type { Credential } from "@/contracts";
import { useAgentCatalog } from "@/data/agent-catalog-hooks";
import { usePickerRoster } from "@/data/hooks";
import type { SeatPick } from "@/data/team-plans-client";
import { KIND_LABEL, providerLabel } from "@/lib/credential-catalog";
import { selectorVerdictsWithCatalog } from "@/lib/harness-routing";

/** Offer one ordinary harness card or a credential for the authored command. */
export function TeamSeatPicker({ user, credentials, vaultError, pick, change }: {
  credentials?: readonly Credential[]; vaultError: boolean;
  user: string; pick?: SeatPick; change: (next?: SeatPick) => void;
}) {
  const targets = useMemo(() => pick && "harness" in pick ? [pick] : [], [pick]);
  const agents = usePickerRoster(user, targets);
  const catalog = useAgentCatalog(user);
  const options = selectorVerdictsWithCatalog(agents, catalog.data?.items);

  return <div className="@container min-w-0">
    <div className={targets.length ? "min-w-0" : "grid min-w-0 items-start gap-3 @[32rem]:grid-cols-2"}>
      {!targets.length && <div className="grid min-w-0 gap-1">
        <label className="grid min-w-0 gap-1">
          <span className="text-xs font-medium text-text">Credential</span>
          <select aria-label="Credential" className="input h-8 min-w-0 w-full text-xs"
            value={pick?.credentialId ?? ""} disabled={!credentials}
            onChange={(event) => change(event.target.value ? { credentialId: event.target.value } : undefined)}>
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
      </div>}
      <AgentSelector agents={options} rows={agents.rows} rowErrors={agents.rowErrors}
        unreadable={agents.unreadable} targets={targets} onTargetsChange={(next) => change(next[0])}
        isLoading={agents.isPending} devUserId={user} credentials={credentials}
        maxTargets={1} offerCompaction={false} onLoadAgentModels={agents.loadAgentModels} />
    </div>
  </div>;
}
