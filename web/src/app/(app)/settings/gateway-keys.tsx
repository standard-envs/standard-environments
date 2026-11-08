"use client";

import { useState } from "react";

import { Button } from "@/components/ui/button";
import type { CreatedGatewayKey } from "@/data/gateway-keys-client";
import { useCreateGatewayKey, useGatewayKeys, useRevokeGatewayKey } from "@/data/gateway-keys-hooks";
import { useIdentity } from "@/lib/identity";
import { formatViewerDate } from "@/lib/utils";

/** Keys for calling models from another machine, each tied to one saved API key. */
export function GatewayKeys() {
  const { identity } = useIdentity();
  const listing = useGatewayKeys(identity.userId);
  const create = useCreateGatewayKey(identity.userId);
  const revoke = useRevokeGatewayKey(identity.userId);
  const [label, setLabel] = useState("");
  const [picked, setPicked] = useState("");
  const [days, setDays] = useState("90");
  // Held apart from the mutation, so clearing an error while typing never hides a new key.
  const [shown, setShown] = useState<CreatedGatewayKey | null>(null);
  const parsedDays = Number(days);
  const validDays = days.trim() !== "" && Number.isInteger(parsedDays) && parsedDays >= 1 && parsedDays <= 365;
  const options = listing.data?.credentials ?? [];
  const items = listing.data?.items ?? [];
  // The first saved key stands until one is picked, or when the picked one is gone.
  const credentialId = options.some((option) => option.credentialId === picked) ? picked : (options[0]?.credentialId ?? "");
  const lines = shown ? shown.env.map((line) => `${line.name}=${line.value}`) : [];
  const failures = [create.error, revoke.error, listing.error].filter((error) => error !== null);

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <p data-docs-target="settings-gateway-keys-about" tabIndex={-1} className="max-w-3xl text-[13px] leading-relaxed text-muted">
        Keys for calling models from another machine. Each key uses one of your saved API keys, so
        your provider key stays off that machine. Your tool names the model and your provider
        bills you.
      </p>

      <section data-docs-target="settings-gateway-keys-create" tabIndex={-1} className="surface-card space-y-3 p-4">
        <h2 className="text-[12.5px] font-medium">Create a key</h2>
        {listing.data && !listing.data.enabled ? (
          <p className="text-[11.5px] text-faint">Gateway keys are off on this deployment.</p>
        ) : null}
        {listing.data?.enabled && options.length === 0 ? (
          <p className="text-[11.5px] text-faint">
            Save an API key under Credentials first. A sign-in cannot back a gateway key.
          </p>
        ) : null}
        {listing.data?.enabled && options.length > 0 ? (
          <div className="flex flex-wrap items-end gap-4 text-[12px]">
            <label className="grid gap-1">
              <span className="text-[10.5px] text-faint">Name</span>
              <input
                value={label}
                maxLength={100}
                placeholder="beast"
                // Never while a create is in flight: reset would detach it and lose the new key.
                onChange={(event) => { if (!create.isPending) create.reset(); setLabel(event.target.value); }}
                className="input w-48"
              />
            </label>
            <label className="grid gap-1">
              <span className="text-[10.5px] text-faint">Saved API key</span>
              <select className="input w-72" value={credentialId} onChange={(event) => setPicked(event.target.value)}>
                {options.map((option) => (
                  <option key={option.credentialId} value={option.credentialId}>
                    {option.label ?? option.provider} ({option.provider}, {option.hint})
                  </option>
                ))}
              </select>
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
              // One unacknowledged key at a time: a second create would replace the first.
              disabled={!label.trim() || !credentialId || !validDays || create.isPending || shown !== null}
              onClick={() => create.mutate(
                { label: label.trim(), credentialId, expiresInDays: parsedDays },
                {
                  onSuccess: (created) => {
                    setShown(created);
                    setLabel("");
                    setDays("90");
                  },
                },
              )}
            >
              {create.isPending ? "Creating…" : "Create key"}
            </Button>
          </div>
        ) : null}
        {shown ? (
          <div role="status" className="space-y-1 text-[12px]">
            <p>Copy this key now. It is not shown again. Paste the pair your tool reads.</p>
            <code className="block whitespace-pre-wrap break-all rounded bg-elev p-2 font-mono text-[11.5px]">
              {lines.length > 0 ? lines.join("\n") : shown.key}
            </code>
            <Button size="sm" onClick={() => setShown(null)}>I have copied it</Button>
          </div>
        ) : null}
      </section>

      <section data-docs-target="settings-gateway-keys-revoke" tabIndex={-1} className="surface-card space-y-2 p-4">
        <h2 className="text-[12.5px] font-medium">Your gateway keys</h2>
        {listing.isLoading ? <p className="text-[11.5px] text-faint">Loading…</p> : null}
        {listing.data && items.length === 0 ? <p className="text-[11.5px] text-faint">No active gateway keys.</p> : null}
        <ul className="divide-y divide-border text-[12px]">
          {items.map((key) => (
            <li key={key.keyId} className="flex flex-wrap items-center gap-4 py-2">
              <span className="font-medium">{key.label}</span>
              <span className="text-muted">{key.credentialLabel ?? key.provider}</span>
              <code className="font-mono text-[11.5px] text-muted">…{key.lastFour}</code>
              <span className="text-faint">created {formatViewerDate(key.createdAt)}</span>
              <span className="text-faint">expires {formatViewerDate(key.expiresAt)}</span>
              <Button
                variant="danger"
                size="sm"
                disabled={revoke.isPending}
                onClick={() => revoke.mutate(key.keyId, {
                  // A revoked key's text is useless, so stop showing it.
                  onSuccess: () => setShown((current) => (current?.gatewayKey.keyId === key.keyId ? null : current)),
                })}
                aria-label={`Revoke ${key.label}`}
              >
                Revoke
              </Button>
            </li>
          ))}
        </ul>
      </section>

      {failures.length > 0 ? (
        <p role="alert" className="font-mono text-[11px] text-err">
          {failures.map((error) => error.message).join(" · ")}
        </p>
      ) : null}
    </div>
  );
}
