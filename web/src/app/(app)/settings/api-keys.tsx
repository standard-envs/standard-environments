"use client";

import { queryView, useMarkContent } from "@/lib/page-reads";
import Link from "next/link";
import { useEffect, useState } from "react";

import { Button, buttonVariants } from "@/components/ui/button";
import { useApiKeys, useCreateApiKey, useRevokeApiKey } from "@/data/api-keys-hooks";
import { API_KEYS_GUIDE, guideHref } from "@/lib/guide-links";
import { capabilitiesFor, useIdentity } from "@/lib/identity";
import { MAX_TIMEOUT_MS } from "@/lib/timers";
import { formatViewerDate } from "@/lib/utils";

import { ApiKeyRuns } from "./api-key-runs";
import { settingsSectionHref } from "./settings-sections";

/** The user's own keys for the `ge` CLI: create one (secret shown once), list, revoke. */
export function ApiKeys() {
  const { identity } = useIdentity();
  const { canWrite } = capabilitiesFor(identity);
  const keys = useApiKeys(identity.userId);
  const create = useCreateApiKey(identity.userId, keys.data);
  const revoke = useRevokeApiKey(identity.userId, keys.data);
  const [label, setLabel] = useState("");
  const [expandedRuns, setExpandedRuns] = useState<ReadonlySet<string>>(new Set());
  const [openRun, setOpenRun] = useState<{ scope: string; runId: string } | null>(null);
  // Every key expires: 90 days unless chosen, a year at most (ADR-0013).
  const [days, setDays] = useState("90");
  // Held apart from the mutation, so clearing an error while typing never hides a new key.
  const [shownKey, setShownKey] = useState<{
    key: string;
    prefix: string;
    reachesModels: boolean;
    gatewayBaseUrl: string | null;
  } | null>(null);
  useMarkContent(queryView(keys, { keepsData: true }) === "content");
  const parsedDays = Number(days);
  const validDays = days.trim() !== "" && Number.isInteger(parsedDays) && parsedDays >= 1 && parsedDays <= 365;
  const [now, setNow] = useState(() => Date.now());
  // One wait at the nearest key expiry, re-armed when the rows change (Code rule 11).
  useEffect(() => {
    const current = Date.now();
    const deadlines = (keys.data ?? [])
      .flatMap(/** A live key's expiry time, if it has one. */ (key) =>
        key.revokedAt === null && key.expiresAt !== null ? [Date.parse(key.expiresAt)] : [])
      .filter(/** A deadline the shown clock already passed needs no wait. */ (at) => at > now);
    if (deadlines.length === 0) return;
    const delay = Math.min(...deadlines) - current;
    const timer = setTimeout(() => setNow(Date.now()), Math.max(0, Math.min(delay, MAX_TIMEOUT_MS)));
    return () => clearTimeout(timer);
  }, [keys.data, now]);
  // A revoked or expired key no longer counts as live.
  const live = (keys.data ?? []).filter(
    (key) => key.revokedAt === null && (key.expiresAt === null || Date.parse(key.expiresAt) > now),
  );

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <div data-docs-target="settings-api-keys-cli" tabIndex={-1} className="flex max-w-3xl flex-wrap items-center gap-3 text-[13px] text-muted">
        <p>Keys for the <code>se</code> command line and for calling models.</p>
        <Link href={guideHref(settingsSectionHref("api-keys"), API_KEYS_GUIDE)} className={buttonVariants({ size: "sm" })} data-docs-opens-guide="">
          How to use a key
        </Link>
      </div>

      {/* Keys exist for `se push`, which only an account that can write may use. */}
      {canWrite ? (
      <section data-docs-target="settings-api-keys-create" tabIndex={-1} className="surface-card space-y-3 p-4">
        <h2 className="text-[12.5px] font-medium">Create a key</h2>
        <div className="flex flex-wrap items-end gap-4 text-[12px]">
          <label className="grid gap-1">
            <span className="text-[10.5px] text-faint">Name</span>
            <input
              value={label}
              maxLength={100}
              placeholder="laptop"
              // Never while a create is in flight: reset would detach it and lose the new key.
              onChange={(event) => { if (!create.isPending) create.reset(); setLabel(event.target.value); }}
              className="input w-48"
            />
          </label>
          <label className="grid gap-1">
            <span className="text-[10.5px] text-faint">Expires after (days)</span>
            <input
              type="number"
              min="1"
              max="365"
              value={days}
              onChange={(event) => setDays(event.target.value)}
              className="input w-32"
            />
          </label>
          <Button
            variant="primary"
            // One unacknowledged secret at a time: a second create would replace the first.
            disabled={!label.trim() || !validDays || create.isPending || shownKey !== null}
            onClick={() => create.mutate(
              { label: label.trim(), expiresInDays: parsedDays },
              {
                onSuccess: (created) => {
                  setShownKey({
                    key: created.key,
                    prefix: created.apiKey.prefix,
                    reachesModels: created.reachesModels,
                    gatewayBaseUrl: created.gatewayBaseUrl,
                  });
                  setLabel("");
                  setDays("90");
                },
              },
            )}
          >
            {create.isPending ? "Creating…" : "Create key"}
          </Button>
        </div>
        {shownKey ? (
          <div role="status" className="space-y-1 text-[12px]">
            <p>Copy this key now. It is not shown again.</p>
            <code className="block break-all rounded bg-elev p-2 font-mono text-[11.5px]">{shownKey.key}</code>
            {shownKey.reachesModels && shownKey.gatewayBaseUrl ? (
              <p>To call models, put it where Credentials says <code className="font-mono">&lt;your SE key&gt;</code>.</p>
            ) : shownKey.gatewayBaseUrl ? (
              <p className="text-err">This key works for the command line but could not be set up to call models. Revoke it and create another.</p>
            ) : null}
            <Button size="sm" onClick={() => { create.reset(); setShownKey(null); }}>I have copied it</Button>
          </div>
        ) : null}
      </section>
      ) : null}

      <section data-docs-target="settings-api-keys-revoke" tabIndex={-1} className="surface-card space-y-2 p-4">
        <h2 className="text-[12.5px] font-medium">Your keys</h2>
        {keys.isLoading ? <p className="text-[11.5px] text-faint">Loading…</p> : null}
        {keys.data && live.length === 0 ? <p className="text-[11.5px] text-faint">No active keys.</p> : null}
        <ul className="divide-y divide-border text-[12px]">
          {live.map((key) => (
            <li key={`${identity.userId}:${key.prefix}`} className="flex flex-wrap items-center gap-4 py-2">
              <span className="font-medium">{key.label ?? "unnamed"}</span>
              <code className="font-mono text-[11.5px] text-muted">{key.startsWith}…</code>
              <span className="text-faint">created {formatViewerDate(key.createdAt)}</span>
              <span className="text-faint">
                {key.lastUsedAt ? `last used ${formatViewerDate(key.lastUsedAt)}` : "never used"}
              </span>
              {key.expiresAt ? <span className="text-faint">expires {formatViewerDate(key.expiresAt)}</span> : null}
              <Button
                size="sm"
                aria-label={`Runs for ${key.label ?? key.prefix}`}
                aria-expanded={expandedRuns.has(`${identity.userId}:${key.prefix}`)}
                aria-controls={expandedRuns.has(`${identity.userId}:${key.prefix}`) ? `key-runs-${key.prefix}` : undefined}
                onClick={() => {
                  const id = `${identity.userId}:${key.prefix}`;
                  setExpandedRuns((current) => {
                    const next = new Set(current);
                    if (next.has(id)) next.delete(id); else next.add(id);
                    return next;
                  });
                  setOpenRun((current) => (current?.scope === id ? null : current));
                }}
              >Runs</Button>
              <Button
                variant="danger"
                size="sm"
                disabled={revoke.isPending}
                onClick={() => revoke.mutate(key.prefix, {
                  // A revoked key's secret is useless.
                  onSuccess: () => setShownKey((shown) => (shown?.prefix === key.prefix ? null : shown)),
                })}
                aria-label={`Revoke ${key.label ?? key.prefix}`}
              >
                Revoke
              </Button>
              {expandedRuns.has(`${identity.userId}:${key.prefix}`) ? (
                <section id={`key-runs-${key.prefix}`} aria-label={`Runs for ${key.label ?? key.prefix}`} className="w-full rounded border border-border p-3">
                  <ApiKeyRuns
                    key={`${identity.userId}:${key.prefix}`}
                    prefix={key.prefix}
                    openRunId={openRun?.scope === `${identity.userId}:${key.prefix}` ? openRun.runId : null}
                    onToggleRun={(runId) => {
                      const scope = `${identity.userId}:${key.prefix}`;
                      setOpenRun((current) => (current?.scope === scope && current.runId === runId ? null : { scope, runId }));
                    }}
                  />
                </section>
              ) : null}
            </li>
          ))}
        </ul>
      </section>

      {/* Every failing operation is named, so a failed revoke is not hidden by an older refusal. */}
      {keys.error || create.error || revoke.error ? (
        <p role="alert" className="font-mono text-[11px] text-err">
          {[create.error, revoke.error, keys.error].filter((e) => e).map((e) => e?.message).join(" · ")}
        </p>
      ) : null}
    </div>
  );
}
