"use client";

import { useMemo } from "react";

import { AgentSelector } from "@/components/agent-selector";
import { useAgentCatalog } from "@/data/agent-catalog-hooks";
import { usePickerRoster, useVault } from "@/data/hooks";
import type { SeatPick } from "@/data/team-plans-client";
import { KIND_LABEL, providerLabel } from "@/lib/credential-catalog";
import { selectorVerdictsWithCatalog } from "@/lib/harness-routing";

/** Offer one ordinary harness card or a credential for the authored command. */
export function TeamSeatPicker({ user, pick, change }: {
  user: string; pick?: SeatPick; change: (next?: SeatPick) => void;
}) {
  const vault = useVault(user);
  const credentials = vault.resources.credentials;
  const targets = useMemo(() => pick && "harness" in pick ? [pick] : [], [pick]);
  const agents = usePickerRoster(user, targets);
  const catalog = useAgentCatalog(user);
  const options = selectorVerdictsWithCatalog(agents, catalog.data?.items);

  return <>
    {!targets.length && <label className="grid min-w-0 gap-1 text-muted">
      Credential for task default
      <select aria-label="Credential for task default" className="input min-w-0 w-full"
        value={pick?.credentialId ?? ""} disabled={!credentials}
        onChange={(event) => change(event.target.value ? { credentialId: event.target.value } : undefined)}>
        <option value="">Use task default</option>
        {credentials?.map((credential) => <option key={credential.id} value={credential.id} disabled={!credential.usable}>
          {credential.label} · {providerLabel(credential.provider)} · {KIND_LABEL[credential.kind]}
        </option>)}
      </select>
    </label>}
    <div className="min-w-0 border-t border-border pt-3">
      <h5 className="mb-2 font-semibold">Change harness or model</h5>
      <AgentSelector agents={options} rows={agents.rows} rowErrors={agents.rowErrors}
        unreadable={agents.unreadable} targets={targets} onTargetsChange={(next) => change(next[0])}
        isLoading={agents.isPending} devUserId={user} credentials={credentials}
        maxTargets={1} onLoadAgentModels={agents.loadAgentModels} />
    </div>
  </>;
}
