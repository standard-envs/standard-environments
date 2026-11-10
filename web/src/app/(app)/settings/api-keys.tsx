"use client";

import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { useApiKeys, useCreateApiKey, useRevokeApiKey } from "@/data/api-keys-hooks";
import { capabilitiesFor, useIdentity } from "@/lib/identity";
import { formatViewerDate } from "@/lib/utils";

/** The user's own keys for the `ge` CLI: create one (secret shown once), list, revoke. */
export function ApiKeys() {
  const { identity } = useIdentity();
  const { canWrite } = capabilitiesFor(identity);
  const keys = useApiKeys(identity.userId);
  const create = useCreateApiKey(identity.userId);
  const revoke = useRevokeApiKey(identity.userId);
  const [label, setLabel] = useState("");
  // Every key expires: 90 days unless chosen, a year at most (ADR-0013).
  const [days, setDays] = useState("90");
  // Held apart from the mutation, so clearing an error while typing never hides a new key.
  const [shownKey, setShownKey] = useState<{
    key: string;
    prefix: string;
    reachesModels: boolean;
    gatewayBaseUrl: string | null;
  } | null>(null);
  const parsedDays = Number(days);
  const validDays = days.trim() !== "" && Number.isInteger(parsedDays) && parsedDays >= 1 && parsedDays <= 365;
  const [now, setNow] = useState(() => Date.now());
  // A key that expires while the page is open leaves the active list within half a minute.
  useEffect(() => {
    // A local clock that reads nothing from the server, so it is not a poll (Code rule 10).
    // eslint-disable-next-line no-restricted-syntax
    const timer = setInterval(() => setNow(Date.now()), 30_000);
    return () => clearInterval(timer);
  }, []);
  // A revoked or expired key no longer counts as live.
  const live = (keys.data ?? []).filter(
    (key) => key.revokedAt === null && (key.expiresAt === null || Date.parse(key.expiresAt) > now),
  );

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <p data-docs-target="settings-api-keys-cli" tabIndex={-1} className="max-w-3xl text-[13px] leading-relaxed text-muted">
        Keys for the <code>se</code> command line: <code>se auth --url {"<site>"}/api/ge</code>, then{" "}
        <code>se push</code>. A key acts as you. It can upload and run tasks but cannot make or revoke
        keys; do that here. A key made here also calls models on every API key saved under Credentials,
        from any machine: put the saved key&apos;s name in the URL. One made before this arrived can&apos;t, so
        make a new key. Sign-ins can&apos;t be used this way.
      </p>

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
              <div className="space-y-1">
                <p>To call models from any machine, put the saved key&apos;s name in the URL. Change the name to use another saved key.</p>
                <pre className="overflow-x-auto rounded bg-elev p-2 font-mono text-[11.5px]">{
                  `export ANTHROPIC_BASE_URL=${shownKey.gatewayBaseUrl}/k/<saved key name>\nexport ANTHROPIC_API_KEY=${shownKey.key}`
                }</pre>
              </div>
            ) : shownKey.gatewayBaseUrl ? (
              <p className="text-err">This key works for the command line but could not be set up to call models. Revoke it and create another.</p>
            ) : null}
            <Button size="sm" onClick={() => setShownKey(null)}>I have copied it</Button>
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
            <li key={key.prefix} className="flex flex-wrap items-center gap-4 py-2">
              <span className="font-medium">{key.label ?? "unnamed"}</span>
              <code className="font-mono text-[11.5px] text-muted">{key.startsWith}…</code>
              <span className="text-faint">created {formatViewerDate(key.createdAt)}</span>
              <span className="text-faint">
                {key.lastUsedAt ? `last used ${formatViewerDate(key.lastUsedAt)}` : "never used"}
              </span>
              {key.expiresAt ? <span className="text-faint">expires {formatViewerDate(key.expiresAt)}</span> : null}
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
