"use client";

import Link from "next/link";

import { pluginSettingsHref } from "@/app/(app)/settings/settings-sections";
import { useRemovedCredential, useVault } from "@/data/hooks";
import { usePluginCards } from "@/data/plugin-cards-hooks";
import { KIND_LABEL } from "@/lib/credential-catalog";
import { useIdentity } from "@/lib/identity";

const LABEL = "CLI proxy / API keys";
const REFINEMENT_PLUGIN = "workflow-refinement";
const REFINEMENT_ROLE = "agent";

/** What the viewer's own `workflow-refinement` card picks, named from their credentials vault. */
function useWorkflowProxyLine(userId: string) {
  const plugins = usePluginCards();
  const vault = useVault(userId);
  const card = plugins.data?.find((each) => each.plugin === REFINEMENT_PLUGIN);
  const pick = card?.roles?.find((role) => role.role === REFINEMENT_ROLE);
  const credentialId = card && card.launch !== "off" ? (pick?.credentialId ?? undefined) : undefined;
  const live = credentialId ? vault.resources.credentials?.find((row) => row.id === credentialId) : undefined;
  const removed = useRemovedCredential(userId, credentialId, vault.resources.credentials);
  return { plugins, vault, card, credentialId, live, removed };
}

/** Dev's "CLI proxy / API keys" line showing the viewer's Settings, Plugins pick; hidden for non-owners. */
export function WorkflowProxyLine({ owned = true }: { owned?: boolean }) {
  const { identity } = useIdentity();
  if (!owned) return null;
  return <OwnerProxyLine userId={identity.userId} />;
}

/** The line for the viewer's own Workflow refinement pick, with a link to Settings, Plugins. */
function OwnerProxyLine({ userId }: { userId: string }) {
  const { plugins, vault, card, credentialId, live, removed } = useWorkflowProxyLine(userId);
  const href = pluginSettingsHref(REFINEMENT_PLUGIN);
  const link = (
    <Link href={href} className="text-accent hover:underline">
      Settings, Plugins, Workflow refinement
    </Link>
  );

  if (plugins.isError) {
    return (
      <p role="alert" className="font-mono text-[11.5px] text-err">
        Could not read the plugins.
      </p>
    );
  }
  if (plugins.isPending && !plugins.data) {
    return (
      <p role="status" className="font-mono text-[11px] text-faint">
        {LABEL} · loading…
      </p>
    );
  }
  if (!card) return null;

  let value: string;
  let tone = "text-muted";
  let alert = false;
  if (card.launch === "off") {
    value = "Off";
  } else if (!credentialId) {
    value = "Uses your defaults";
  } else if (vault.error) {
    value = "Could not load credentials.";
    tone = "text-err";
    alert = true;
  } else if (vault.resources.credentials === undefined) {
    return (
      <p role="status" className="flex flex-wrap items-center gap-1.5 font-mono text-[11.5px] text-faint">
        <span>{LABEL}</span>
        <span>· loading…</span>
        {link}
      </p>
    );
  } else if (live) {
    const kind = KIND_LABEL[live.kind] ?? live.kind;
    value = live.usable ? `${live.label} · ${kind}` : `${live.label} · ${kind} · Unavailable`;
    tone = live.usable ? "text-ok" : "text-warn";
  } else if (removed) {
    value = `${removed.label} — removed`;
    tone = "text-warn";
  } else {
    value = "Credential unavailable";
    tone = "text-warn";
  }

  return (
    <p role={alert ? "alert" : undefined} className="flex flex-wrap items-center gap-1.5 font-mono text-[11.5px]">
      <span className="text-text">{LABEL}</span>
      <span className={tone}>{value}</span>
      <span className="text-faint">·</span>
      {link}
    </p>
  );
}
