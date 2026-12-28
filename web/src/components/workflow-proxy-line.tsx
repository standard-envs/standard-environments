"use client";

import Link from "next/link";

import { pluginSettingsHref } from "@/app/(app)/settings/settings-sections";
import { useRemovedCredential, useVault } from "@/data/hooks";
import { usePluginCards } from "@/data/plugin-cards-hooks";
import { KIND_LABEL } from "@/lib/credential-catalog";
import { useIdentity } from "@/lib/identity";

const LABEL = "Plugins pick";
const REFINEMENT_PLUGIN = "workflow-refinement";
const REFINEMENT_ROLE = "agent";

/** Keep the viewer's private reads off another owner's workflow and lane pages. */
export function WorkflowProxyLine({ owned = true }: { owned?: boolean }) {
  return owned ? <OwnerProxyLine /> : null;
}

/** The viewer's Plugins choice, which a workflow or lane can override. */
function OwnerProxyLine() {
  const plugins = usePluginCards();
  if (plugins.isError) {
    return <p role="alert" className="font-mono text-[11.5px] text-err">Could not read the plugins.</p>;
  }
  if (plugins.isPending && !plugins.data) {
    return <p role="status" className="font-mono text-[11px] text-faint">{LABEL}: loading…</p>;
  }
  const card = plugins.data?.find(/** The workflow card. */ (each) => each.plugin === REFINEMENT_PLUGIN);
  if (!card) return null;
  const pick = card.roles?.find(/** One pick for planner and builder. */ (role) => role.role === REFINEMENT_ROLE);
  const agentSummary = [pick?.agent, pick?.pickedModel ?? pick?.model].filter(Boolean).join(" · ");
  return (
    <p className="flex flex-wrap items-center gap-1.5 font-mono text-[11.5px]">
      <span className="text-muted">{LABEL}:</span>
      {card.launch === "off" ? (
        <span className="text-muted">Off</span>
      ) : pick?.credentialId ? (
        <>
          {agentSummary ? (
            <>
              <span className="text-text">{agentSummary}</span>
              <span aria-hidden="true" className="text-faint">·</span>
            </>
          ) : null}
          <PickedCredential credentialId={pick.credentialId} />
        </>
      ) : (
        <span className="text-muted">Uses your defaults</span>
      )}
      <span aria-hidden="true" className="text-faint">·</span>
      <Link
        href={pluginSettingsHref(REFINEMENT_PLUGIN)}
        aria-label="Change Workflow refinement plugin pick in Settings"
        className="text-accent hover:underline"
      >
        Change
      </Link>
    </p>
  );
}

/** Read the viewer's credential metadata only for a saved pick on an enabled card. */
function PickedCredential({ credentialId }: { credentialId: string }) {
  const { identity } = useIdentity();
  const vault = useVault(identity.userId);
  const { credentials } = vault.resources;
  const removed = useRemovedCredential(identity.userId, credentialId, credentials);
  if (vault.error) return <span role="alert" className="text-err">Could not load credentials.</span>;
  if (!credentials) return <span role="status" className="text-faint">loading…</span>;
  const live = credentials.find(/** Match the saved choice. */ (row) => row.id === credentialId);
  if (live) {
    return (
      <span className={live.usable ? "text-ok" : "text-warn"}>
        {live.label} ({KIND_LABEL[live.kind]}){live.usable ? null : " · Unavailable"}
      </span>
    );
  }
  return <span className="text-warn">{removed ? `${removed.label} — removed` : "Credential unavailable"}</span>;
}
