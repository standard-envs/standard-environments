"use client";

/**
 * The credential vault, OpenRouter-style (SPEC §5.3c, §8.4j — ticket 101).
 *
 * Four things this module is careful about, in descending order of how badly
 * getting them wrong would hurt:
 *
 * 1. **It never renders a secret, because it is never given one.** The module
 *    contract hands it `Credential[]`, which has no secret field, and the
 *    server has no endpoint that would populate one. The only place a secret
 *    exists in this file is inside the add form's own component state, and it
 *    is cleared before the request is awaited.
 * 2. **An unusable credential is shown disabled with its reason, not hidden.**
 *    A missing row makes "why can I not run Codex?" unanswerable, which is the
 *    exact support thread SPEC §8.4a's derived-selector rule exists to
 *    prevent.
 * 3. **The server's refusal is rendered verbatim and prominently.** A 422 that
 *    names the wrong file and the command that mints the right one is worth
 *    more than every hint on this page, and burying it in small grey text
 *    throws that away.
 * 4. **It describes what is, and does not pre-deny what is not.** This panel
 *    used to assert that runs on your own credential were "self-testing only"
 *    and could never be delivered against an RFQ or counted in a benchmark.
 *    That was false: nothing filters a run out of a benchmark by credential
 *    source (counting turns on the receipt, not on whose key paid), and
 *    marketplace delivery rules are not settled. Copy here states the funding
 *    and metering facts and leaves unsettled policy unstated.
 *
 * Provider and kind options come from the server registry, not a table here —
 * see `lib/credential-catalog.ts`.
 */

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Chip, Glyph } from "@/components/ui/chip";
import { EntityChip } from "@/components/ui/entity-chip";
import {
  CREDENTIAL_NAME_PATTERN,
  CREDENTIAL_NAME_RULE,
  MAX_CREDENTIAL_LABEL_LENGTH,
  MIN_CREDENTIAL_LENGTH,
  type CliListing,
  type Credential,
  type CredentialDraft,
  type SavedTailnet,
  type TailnetChange,
  type CredentialKind,
  type CredentialPatch,
  type CredentialProvider,
  type CredentialUsage,
} from "@/contracts";
import {
  KIND_LABEL,
  expiryNote,
  healthPresentation,
  isServiceProvider,
  providerDelivery,
  providerGlyph,
  providerLabel,
  filterProviderOptions,
  secretDescriptor,
  type ProviderOption,
} from "@/lib/credential-catalog";
import { API_KEYS_GUIDE, CALL_MODELS_BLOCK } from "@/lib/guide-links";
import { cn } from "@/lib/utils";

import type { ModuleProps } from "../types";
import {
  balanceError,
  BalanceField,
  shortDay,
  statedFrom,
  today,
} from "./balance-field";
import type { CredentialVaultConfig } from "./manifest";

type Props = ModuleProps<
  CredentialVaultConfig,
  "credentials" | "credentialOptions" | "credentialUsage",
  | "credentials.add"
  | "credentials.revoke"
  | "credentials.setDefault"
  | "credentials.update"
  | "credentials.tailnets"
  | "credentials.checkUsage"
  | "credentials.refreshModels"
  | "credentials.refreshCatalog"
  | "ui.openGuide"
>;

/** Stored sign-ins. Layout flags and admin capability gate the refresh controls. */
export default function CredentialVault({
  instanceId,
  config,
  data,
  actions,
  capabilities,
}: Props) {
  const [networks, setNetworks] = useState<readonly SavedTailnet[]>([]);
  const [listError, setListError] = useState("");
  const networkRevision = useRef(0);
  const savedTailnets = actions["credentials.tailnets"];
  const loadNetworks = useCallback(async () => {
    const revision = ++networkRevision.current;
    try {
      const rows = await savedTailnets();
      if (revision !== networkRevision.current || !rows) return;
      setNetworks(rows);
      setListError("");
    } catch {
      if (revision === networkRevision.current) setListError("Could not load Tailscale keys.");
    }
  }, [savedTailnets]);
  const [managing, setManaging] = useState(false);
  const [adding, setAdding] = useState(false);
  const [showRevoked, setShowRevoked] = useState(false);
  const [checking, setChecking] = useState(false);
  const [usageError, setUsageError] = useState<string | null>(null);
  // Review (2026-11-19), shown invalid: refresh state stays here. A row component and
  // a catalog-header split would not change what a click does.
  const [modelsPending, setModelsPending] = useState<ReadonlySet<string>>(() => new Set());
  const [modelsNotes, setModelsNotes] = useState<ReadonlyMap<string, ModelsNote>>(() => new Map());
  const [modelsErrors, setModelsErrors] = useState<ReadonlyMap<string, string>>(() => new Map());
  const [catalogPending, setCatalogPending] = useState(false);
  const [catalogNote, setCatalogNote] = useState<string | null>(null);
  const [catalogError, setCatalogError] = useState<string | null>(null);
  // Stored rows read their task marker here too: only `providers` narrows this list,
  // and no layout sets it (settings-credentials in layouts.ts), so no row loses it.
  const options = useMemo(
    () => filterProviderOptions(data.credentialOptions, config.providers),
    [config.providers, data.credentialOptions],
  );

  const live = data.credentials.filter((credential) => !credential.revokedAt);
  const revoked = data.credentials.filter((credential) => credential.revokedAt);
  const shown = showRevoked ? data.credentials : live;
  // The server stores the last click and hides a read once its key's secret changes.
  const usageById = new Map(data.credentialUsage.map((row) => [row.credentialId, row]));
  const usageRows = live.flatMap((credential) => usageById.get(credential.id) ?? []);
  const adminKeys = live.filter((credential) => credential.kind === "admin_key");

  /** Ask every live credential; the old answers stay on screen until new ones return. */
  async function checkUsage() {
    setChecking(true);
    setUsageError(null);
    try {
      await actions["credentials.checkUsage"]();
    } catch (error) {
      setUsageError(error instanceof Error ? error.message : "Usage check failed.");
    } finally {
      setChecking(false);
    }
  }

  /** Queue a fresh listing for one sign-in. An empty queue is status, not an error. */
  // Review (2026-11-19), shown invalid: the clears stay written out. Each one returns the
  // same map or set when that sign-in is absent, so a helper would not change it.
  async function refreshModels(credential: Credential) {
    const credentialId = credential.id;
    setModelsPending((current) => new Set(current).add(credentialId));
    setModelsErrors((current) => {
      if (!current.has(credentialId)) return current;
      const next = new Map(current);
      next.delete(credentialId);
      return next;
    });
    setModelsNotes((current) => {
      if (!current.has(credentialId)) return current;
      const next = new Map(current);
      next.delete(credentialId);
      return next;
    });
    try {
      const queued = await actions["credentials.refreshModels"](credentialId);
      if (queued) {
        const note = credential.kind === "api_proxy"
          ? { text: "Refreshed proxy models.", empty: false }
          : modelsRefreshNote(queued);
        setModelsNotes((current) => new Map(current).set(credentialId, note));
      }
    } catch (error) {
      setModelsNotes((current) => {
        if (!current.has(credentialId)) return current;
        const next = new Map(current);
        next.delete(credentialId);
        return next;
      });
      setModelsErrors((current) =>
        new Map(current).set(
          credentialId,
          error instanceof Error ? error.message : "Refresh failed.",
        ),
      );
    } finally {
      setModelsPending((current) => {
        if (!current.has(credentialId)) return current;
        const next = new Set(current);
        next.delete(credentialId);
        return next;
      });
    }
  }

  /** Clear every cached catalog. A missing result drops the previous note. */
  async function refreshCatalog() {
    setCatalogPending(true);
    setCatalogError(null);
    setCatalogNote(null);
    try {
      const refreshed = await actions["credentials.refreshCatalog"]();
      if (refreshed) setCatalogNote(catalogRefreshNote(refreshed));
    } catch (error) {
      setCatalogNote(null);
      setCatalogError(error instanceof Error ? error.message : "Refresh failed.");
    } finally {
      setCatalogPending(false);
    }
  }

  return (
    <div>
      <TailnetContext.Provider value={{ savedTailnets, networks, loadNetworks, listError, open: () => setManaging(true) }}>
      <header data-docs-target="settings-credentials-add" tabIndex={-1} className="flex items-center gap-2.5 border-b border-border-soft px-3 py-3">
        <span className="section-label">Stored credentials</span>
        <Chip>{live.length}</Chip>
        <div className="flex-1" />
        {revoked.length > 0 ? (
          <Button
            size="sm"
            aria-pressed={showRevoked}
            onClick={() => setShowRevoked((v) => !v)}
          >
            {showRevoked ? "Hide revoked" : `Show revoked (${revoked.length})`}
          </Button>
        ) : null}
        {config.allowUsageCheck && live.length > 0 ? (
          <Button
            size="sm"
            disabled={checking}
            onClick={() => void checkUsage()}
          >
            {checking ? "Checking…" : "Check usage"}
          </Button>
        ) : null}
        {config.allowCatalogRefresh && capabilities.isAdmin ? (
          <Button
            size="sm"
            disabled={catalogPending}
            onClick={() => void refreshCatalog()}
          >
            {catalogPending ? "Refreshing…" : "Refresh catalog"}
          </Button>
        ) : null}
        {config.allowAdd && options.some((o) => o.kinds.includes("api_proxy")) ? (
          <Button size="sm" aria-expanded={managing} onClick={() => setManaging(!managing)}>
            Tailscale keys
          </Button>
        ) : null}
        {config.allowAdd ? (
          <Button
            variant={adding ? "default" : "primary"}
            size="sm"
            onClick={() => setAdding((v) => !v)}
          >
            {adding ? "Cancel" : "+ Add credential"}
          </Button>
        ) : null}
      </header>
      {managing ? <TailnetManager close={() => setManaging(false)} /> : null}

      {config.showTierNotice ? (
        <p data-docs-target="settings-credentials-gateway" tabIndex={-1} className="border-b border-border-soft bg-elev px-3 py-2 text-[11.5px] leading-relaxed text-muted">
          Your credential funds the model calls; the platform{" "}
          <b className="font-medium text-text">meters compute</b>. Runs made
          with it are recorded and receipted like any other run. Where a
          provider offers both, an OAuth subscription is usually cheaper than
          per-token API billing.
          {options.some((option) => option.delivery === "compute")
            ? " A compute credential is the exception: it starts a run's machines on your own account, and that provider bills you for them."
            : null}
          {options.some((option) => providerDelivery(option.provider, options) === "service")
            || data.credentials.some((credential) => isServiceProvider(credential.provider, options))
            ? " A service credential authenticates an external service and never runs models or starts machines."
            : null}
        </p>
      ) : null}

      {usageError ? (
        <p
          className="border-b border-border-soft px-3 py-2 font-mono text-[10.5px] text-warn"
          role="alert"
        >
          {usageError}
        </p>
      ) : null}
      {catalogError ? (
        <p
          className="border-b border-border-soft px-3 py-2 font-mono text-[10.5px] text-warn"
          role="alert"
        >
          {catalogError}
        </p>
      ) : null}
      {catalogNote ? (
        <p
          // Empty status stays text-ok; text-faint is the usage line and would
          // blend into the row, so status keeps its own color.
          className="border-b border-border-soft px-3 py-2 font-mono text-[10.5px] text-ok"
          role="status"
        >
          {catalogNote}
        </p>
      ) : null}
      {usageRows.length > 0 ? (
        <p className="border-b border-border-soft px-3 py-2 font-mono text-[10.5px] text-faint">
          {usageSummary(usageRows)}
        </p>
      ) : null}

      {adding && config.allowAdd ? (
        <AddCredentialForm
          instanceId={instanceId}
          options={options}
          adminKeys={adminKeys}
          onCancel={() => setAdding(false)}
          onSubmit={async (draft) => {
            await actions["credentials.add"](draft);
            setAdding(false);
          }}
        />
      ) : null}

      <div data-docs-target="settings-credentials-stored" tabIndex={-1}>
        {shown.map((credential) => (
          <CredentialRow
            key={credential.id}
            credential={credential}
            isService={isServiceProvider(credential.provider, options)}
            taskSecretEnv={
              options.find((option) => option.provider === credential.provider)
                ?.taskSecretEnv ?? []
            }
            allowRevoke={config.allowRevoke}
            allowEdit={config.allowEdit}
            allowModelsRefresh={config.allowModelsRefresh}
            refreshingModels={modelsPending.has(credential.id)}
            modelsNote={modelsNotes.get(credential.id) ?? null}
            modelsError={modelsErrors.get(credential.id) ?? null}
            onRefreshModels={() => void refreshModels(credential)}
            usage={credential.revokedAt ? undefined : usageById.get(credential.id)}
            adminKeys={
              offersAdminKey(options, credential.provider)
                ? adminKeys.filter((admin) => admin.provider === credential.provider)
                : []
            }
            assignedTo={live
              .filter((key) => key.adminCredentialId === credential.id)
              .map((key) => key.label)}
            adminLabel={
              data.credentials.find((row) => row.id === credential.adminCredentialId)
                ?.label
            }
            checking={checking}
            onSetDefault={() =>
              void actions["credentials.setDefault"](credential.id)
            }
            onRevoke={() => void actions["credentials.revoke"](credential.id)}
            onOpenGuide={/** Ask the host to open the call-models section of the API keys guide. */ () =>
              actions["ui.openGuide"](API_KEYS_GUIDE, CALL_MODELS_BLOCK)}
            onUpdate={(patch) => actions["credentials.update"](credential.id, patch)}
          />
        ))}

        {shown.length === 0 && !adding ? (
          <div className="grid place-items-center gap-2 px-3 py-10 text-center">
            <div className="text-[24px] opacity-35">◈</div>
            <p className="max-w-[330px] text-[12.5px] leading-relaxed text-faint">
              No credentials stored. Add an OAuth subscription you already pay for
              and runs cost you nothing beyond compute — no balance to top up
              first.
            </p>
          </div>
        ) : null}
      </div>
      </TailnetContext.Provider>
    </div>
  );
}

/** Whether the server offers an admin key for this provider. */
function offersAdminKey(
  options: readonly ProviderOption[],
  provider: CredentialProvider,
): boolean {
  return options.some(
    (option) => option.provider === provider && option.kinds.includes("admin_key"),
  );
}

/** The header line: how many were checked, unread, or failed. */
function usageSummary(rows: readonly CredentialUsage[]): string {
  const unsupported = rows.filter((row) => row.status === "unsupported").length;
  const failed = rows.filter((row) => row.status === "unavailable").length;
  const parts = [`Checked ${rows.length}`];
  if (unsupported === 1) parts.push("1 has no usage read");
  else if (unsupported > 1) parts.push(`${unsupported} have no usage read`);
  if (failed === 1) parts.push("1 failed");
  else if (failed > 1) parts.push(`${failed} failed`);
  return parts.join(" · ");
}

/** A reset time as a short local clock, or blank when it is not a date. */
function clock(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

/** A percent left that does not round a sliver to empty or a nick to full. */
function allowanceLeft(percent: number): string {
  const rounded = Math.round(percent);
  if (percent > 0 && rounded === 0) return "<1% left";
  if (percent < 100 && rounded === 100) return ">99% left";
  return `${rounded}% left`;
}

/** Formatted status note for a models refresh and whether its queue was empty. */
interface ModelsNote {
  text: string;
  empty: boolean;
}

/** Status for a models refresh: an empty queue is a stored-list gap, not an error. */
function modelsRefreshNote(queued: readonly CliListing[]): ModelsNote {
  if (queued.length === 0) return { text: "No stored list to refresh.", empty: true };
  return {
    text: `Queued ${queued.map((pair) => `${pair.harness} ${pair.version}`).join(", ")}.`,
    empty: false,
  };
}

/** Status for a catalog refresh: names every provider the server stored or cleared. */
function catalogRefreshNote(refreshed: readonly string[]): string {
  if (refreshed.length === 0) return "No catalog was refreshed.";
  return `Refreshed ${refreshed.join(", ")}.`;
}

/** The chips for one credential's windows, money, and detail. */
function UsageLine({ usage }: { usage: CredentialUsage }) {
  const tone = usage.status === "ok" ? "text-faint" : "text-warn";
  return (
    <div className="mt-1 flex flex-wrap items-center gap-1.5">
      {usage.windows.map((window) => (
        <Chip key={window.label}>
          {window.label} {allowanceLeft(window.remainingPercent)}
          {window.resetsAt ? ` · resets ${clock(window.resetsAt)}` : ""}
        </Chip>
      ))}
      {usage.spent ? (
        <Chip>
          {usage.spent.label} {usage.spent.amount} {usage.spent.currency}
        </Chip>
      ) : null}
      {usage.balance ? (
        <Chip>
          {usage.balance.label} {usage.balance.amount} {usage.balance.currency}
        </Chip>
      ) : null}
      {usage.detail ? (
        <span className={cn("font-mono text-[10.5px]", tone)}>{usage.detail}</span>
      ) : null}
      <span className="font-mono text-[10.5px] text-faint">
        checked {clock(usage.checkedAt)}
      </span>
    </div>
  );
}

/** One stored sign-in, including its model-list refresh when the layout allows it. */
function CredentialRow({
  credential,
  isService,
  taskSecretEnv,
  allowRevoke,
  allowEdit,
  allowModelsRefresh,
  refreshingModels,
  modelsNote,
  modelsError,
  onRefreshModels,
  usage,
  adminKeys,
  assignedTo,
  adminLabel,
  checking,
  onRevoke,
  onSetDefault,
  onOpenGuide,
  onUpdate,
}: {
  credential: Credential;
  isService: boolean;
  taskSecretEnv: readonly string[];
  allowRevoke: boolean;
  allowEdit: boolean;
  /** Settings layout only: queue a fresh listing for this sign-in. */
  allowModelsRefresh: boolean;
  refreshingModels: boolean;
  modelsNote: ModelsNote | null;
  modelsError: string | null;
  onRefreshModels: () => void;
  usage: CredentialUsage | undefined;
  /** Live admin keys this row's provider offers, for an API key's Edit form. */
  adminKeys: readonly Credential[];
  /** For an admin key: the names of the API keys assigned to it. */
  assignedTo: readonly string[];
  /** For an API key: its assigned admin key's name, revoked or not. */
  adminLabel: string | undefined;
  checking: boolean;
  onRevoke: () => void;
  onSetDefault: () => void;
  /** Opens the guide section that says how to call models on this key. */
  onOpenGuide: () => void;
  onUpdate: (patch: CredentialPatch) => Promise<void>;
}) {
  const [editing, setEditing] = useState(false);
  // The row's Close would unmount a pending save and hide its refusal.
  const [saving, setSaving] = useState(false);
  const revoked = Boolean(credential.revokedAt);
  /* An OAuth bundle's embedded expiry is the ACCESS token's (about an hour);
     the refresh token renews it, so recording that timestamp as the
     credential's expiry would mark a healthy credential expired within the
     hour. "expiry unknown" was truthful but read as a gap (principal,
     2026-08-26) — for refresh-managed subscriptions, say what actually
     happens instead. */
  // An admin key is never runnable by design, so it is not shown as a broken key.
  const admin = credential.kind === "admin_key";
  const health = admin
    ? { label: "billing only", tone: "neutral" as const }
    : credential.health === "unknown" && credential.kind === "oauth_subscription"
      ? { label: "auto-refreshed", tone: "neutral" as const }
      : healthPresentation(credential.health);
  const expiry = expiryNote(credential.expiresAt);

  return (
    <div className="border-b border-border-soft">
      <div
        className={cn(
          "flex items-center gap-2.5 px-3 py-2.5",
          !credential.usable && !admin && "opacity-60",
        )}
      >
        <Glyph tone={credential.usable || admin ? "accent" : "faint"} size="lg">
          {providerGlyph(credential.provider)}
        </Glyph>

        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span className="truncate text-[12.5px]">{credential.label}</span>
            {/* The hint is the OpenRouter affordance: recognisable, unusable. */}
            <span className="shrink-0 font-mono text-[10.5px] text-faint">
              {credential.hint}
            </span>
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-1.5">
            <EntityChip kind="provider" value={credential.provider}>
              {providerLabel(credential.provider)}
            </EntityChip>
            <Chip tone={credential.kind === "oauth_subscription" ? "ok" : "neutral"}>
              {KIND_LABEL[credential.kind]}
            </Chip>
            {/* The server's own six-state read. Separate from `usable`, because
                `expiring soon` is runnable and still worth saying out loud. */}
            <Chip tone={health.tone}>{health.label}</Chip>
            {credential.isDefault ? <Chip tone="ok">default</Chip> : null}
            {credential.adminCredentialId && !revoked ? (
              <Chip>{`admin key: ${adminLabel ?? "removed"}`}</Chip>
            ) : null}
            {taskSecretEnv.length > 0 && !revoked ? (
              <Chip>{`tasks: ${taskSecretEnv.join(", ")}`}</Chip>
            ) : null}
            <span className="font-mono text-[10.5px] text-faint">
              added {new Date(credential.createdAt).toLocaleDateString()}
              {credential.lastUsedAt
                ? ` · used ${new Date(credential.lastUsedAt).toLocaleDateString()}`
                : " · never used"}
              {expiry ? ` · ${expiry}` : ""}
            </span>
          </div>
          {admin && !revoked ? (
            <p className="mt-1 font-mono text-[10.5px] text-muted">
              {assignedTo.length > 0
                ? `Reads spend for ${assignedTo.join(", ")}. Never runs a model.`
                : "Reads billing only. Assign it to an API key in that key's Edit."}
              {credential.statedBalance
                ? ` Entered balance ${credential.statedBalance.amount} USD on ${shortDay(credential.statedBalance.on)}.`
                : ""}
            </p>
          ) : credential.unusableReason ? (
            <p className="mt-1 font-mono text-[10.5px] text-warn">
              {credential.unusableReason}
            </p>
          ) : null}
          {usage ? <UsageLine usage={usage} /> : null}
          {modelsNote && !revoked ? (
            <p
              // Empty queue takes warning color rather than success green or
              // usage's text-faint; a queued list stays in ok green.
              className={cn(
                "mt-1 font-mono text-[10.5px]",
                modelsNote.empty ? "text-warn" : "text-ok",
              )}
              role="status"
            >
              {modelsNote.text}
            </p>
          ) : null}
          {modelsError && !revoked ? (
            <p className="mt-1 font-mono text-[10.5px] text-err" role="alert">
              {modelsError}
            </p>
          ) : null}
          {credential.gatewayEnv && !revoked ? (
            <details className="mt-1">
              <summary className="cursor-pointer font-mono text-[10.5px] text-faint">
                call models on this key with an SE key
              </summary>
              {/* Unquoted on purpose (review 2026-11-10): a placeholder left in place fails in
                  the shell instead of being sent as the key; names and URLs need no quoting. */}
              <pre className="mt-1 overflow-x-auto rounded bg-elev p-2 font-mono text-[11px]">
                {Object.entries(credential.gatewayEnv)
                  .map(([name, value]) => `export ${name}=${value}`)
                  .join("\n")}
              </pre>
              <Button size="sm" className="mt-1" data-docs-opens-guide="" onClick={onOpenGuide}>
                How to call models
              </Button>
            </details>
          ) : null}
          {!usage && checking && !revoked ? (
            <p className="mt-1 font-mono text-[10.5px] text-faint">Checking…</p>
          ) : null}
        </div>

        {/* Review (2026-11-19), shown invalid: a live admin key keeps Refresh models. The guide
            gives every live sign-in the button, and an empty queue is status. */}
        {allowModelsRefresh && !revoked ? (
          <Button
            size="sm"
            disabled={refreshingModels}
            onClick={onRefreshModels}
            aria-label={
              refreshingModels
                ? `Refreshing models for ${credential.label}`
                : `Refresh models for ${credential.label}`
            }
          >
            {refreshingModels ? "Refreshing…" : "Refresh models"}
          </Button>
        ) : null}
        {credential.usable && !credential.isDefault && !revoked && !isService ? (
          <Button size="sm" onClick={onSetDefault}>
            Make default
          </Button>
        ) : null}
        {/* Revoked rows stay read-only as before (main had no rename control);
            relabelling one is API-only, since this form replaces live keys. */}
        {allowEdit && !revoked ? (
          <Button
            size="sm"
            aria-expanded={editing}
            onClick={() => setEditing((v) => !v)}
            disabled={saving}
          >
            {editing ? "Close" : "Edit"}
          </Button>
        ) : null}
        {allowRevoke && !revoked ? (
          <Button variant="danger" size="sm" onClick={onRevoke}>
            Revoke
          </Button>
        ) : null}
      </div>
      {editing && !revoked ? (
        <EditCredentialForm
          credential={credential}
          adminKeys={adminKeys}
          onClose={() => setEditing(false)}
          onSave={async (patch) => {
            setSaving(true);
            try {
              await onUpdate(patch);
            } finally {
              setSaving(false);
            }
          }}
        />
      ) : null}
    </div>
  );
}

const FIELD =
  "h-7 w-full rounded-[var(--radius)] border border-border bg-elev px-2 text-[12.5px] text-text outline-none focus:border-accent";

/** The admin key an API key reads its spend through, picked by name. */
function AdminKeyField({
  adminKeys,
  value,
  onChange,
  missing,
}: {
  adminKeys: readonly Credential[];
  value: string;
  onChange: (next: string) => void;
  /** An assigned admin key that is no longer live, kept selectable until changed. */
  missing?: string;
}) {
  return (
    <label className="grid gap-1">
      <span className="font-mono text-[10.5px] text-faint">
        admin key (shows this key&apos;s spend in Check usage)
      </span>
      <select
        aria-label="admin key"
        className={FIELD}
        value={value}
        onChange={(e) => onChange(e.target.value)}
      >
        <option value="">None</option>
        {/* Review: re-picking this restores the saved value, which Edit does not send,
            so it never reaches the server's revoked-admin-key refusal. */}
        {missing ? <option value={missing}>revoked admin key</option> : null}
        {adminKeys.map((admin) => (
          <option key={admin.id} value={admin.id}>
            {admin.label}
          </option>
        ))}
      </select>
    </label>
  );
}

const SHORT_SECRET =
  `A credential shorter than ${MIN_CREDENTIAL_LENGTH} characters is refused: ` +
  "the artifact scrubber would replace every occurrence of it in trial " +
  "logs and verifier output, corrupting them.";

const TailnetContext = createContext<{
  savedTailnets: (change?: TailnetChange) => Promise<readonly SavedTailnet[] | void>;
  networks: readonly SavedTailnet[];
  loadNetworks: () => Promise<void>;
  listError: string;
  open: () => void;
} | null>(null);

/** Reload the shared list when a network control opens. */
function useTailnets() {
  const context = useContext(TailnetContext)!;
  const { loadNetworks } = context;
  useEffect(() => { void loadNetworks(); }, [loadNetworks]);
  return context;
}

/** Manage reusable private networks separately from each provider login. */
function TailnetManager({ close }: { close: () => void }) {
  const { networks, listError, loadNetworks, savedTailnets } = useTailnets();
  const [error, setError] = useState("");
  const [id, setId] = useState("");
  const [label, setLabel] = useState("");
  const [secret, setSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [remove, setRemove] = useState("");
  async function change(value: TailnetChange) {
    setBusy(true);
    setError("");
    try {
      await savedTailnets(value);
      setId(""); setLabel(""); setSecret(""); setRemove("");
      await loadNetworks();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not change Tailscale key.");
    } finally { setBusy(false); }
  }
  return (
    <section className="grid gap-3 border-b border-border-soft p-3">
      <h3 className="section-label">Tailscale keys</h3>
      {listError && (
        <div className="flex items-center gap-2">
          <span role="alert" className="text-warn">{listError}</span>
          <Button size="sm" disabled={busy} onClick={() => void loadNetworks()}>Retry list</Button>
        </div>
      )}
      {networks.map((item) => (
        <div key={item.tailnet_id} className="flex items-center gap-2">
          <span className="flex-1">{item.label}</span>
          <Button size="sm" disabled={busy} onClick={() => {
            setId(item.tailnet_id); setLabel(item.label); setSecret(""); setRemove("");
          }}>Replace key</Button>
          <Button size="sm" disabled={busy} onClick={() => {
            if (remove === item.tailnet_id) void change({ remove });
            else setRemove(item.tailnet_id);
          }}>{remove === item.tailnet_id ? "Confirm removal" : "Remove"}</Button>
        </div>
      ))}
      <div className="grid items-end gap-2 md:grid-cols-2">
        <label className="grid gap-1">Network name
          <input className={FIELD} value={label} onChange={(e) => setLabel(e.target.value)} />
        </label>
        <label className="grid gap-1">Reusable, ephemeral Tailscale auth key
          <input className={FIELD} type="password" autoComplete="new-password" value={secret}
            onChange={(e) => setSecret(e.target.value)} />
        </label>
      </div>
      {error && <span role="alert" className="text-warn">{error}</span>}
      <div className="flex gap-2">
        <Button size="sm" variant="primary" disabled={busy || !label.trim() || !secret.trim()}
          onClick={() => void change({ id, label: label.trim(), secret: secret.trim() })}>
          {id ? "Save replacement" : "Save Tailscale key"}
        </Button>
        <Button size="sm" disabled={busy} onClick={close}>Done</Button>
      </div>
    </section>
  );
}

/** The client key is write-only. Changing the address also requires the key. */
function ProxyFields({ url, secret, onUrl, onSecret, network, onNetwork }: {
  network: string;
  onNetwork: (id: string) => void;
  url: string;
  secret: string;
  onUrl: (value: string) => void;
  onSecret: (value: string) => void;
}) {
  const { networks, open, listError: error } = useTailnets();
  return (
    <div className="mt-2.5 grid gap-2">
      <div className="flex items-end gap-2">
        <label className="grid flex-1 gap-1">
          <span className="font-mono text-[10.5px] text-faint">Proxy network</span>
          <select className={FIELD} value={network} onChange={(e) => onNetwork(e.target.value)}>
            <option value="">Public HTTPS</option>
            {network && !networks.some((row) => row.tailnet_id === network) && (
              <option value={network}>Linked Tailscale key</option>
            )}
            {networks.map((row) => (
              <option value={row.tailnet_id} key={row.tailnet_id}>Tailscale · {row.label}</option>
            ))}
          </select>
        </label>
        <Button type="button" size="sm" onClick={open}>Manage keys</Button>
      </div>
      {error && <span className="text-warn">{error}</span>}
      <label className="grid gap-1">
        <span className="font-mono text-[10.5px] text-faint">Proxy URL</span>
        <input
          type="url"
          className={FIELD}
          value={url}
          placeholder="https://proxy.example.com:8317"
          autoComplete="off"
          onChange={(event) => onUrl(event.target.value)}
        />
      </label>
      <label className="grid gap-1">
        <span className="font-mono text-[10.5px] text-faint">Proxy API key</span>
        <input
          type="password"
          autoComplete="new-password"
          className={FIELD}
          value={secret}
          onChange={(event) => onSecret(event.target.value)}
        />
      </label>
    </div>
  );
}

function EditCredentialForm({
  credential,
  adminKeys,
  onClose,
  onSave,
}: {
  credential: Credential;
  adminKeys: readonly Credential[];
  onClose: () => void;
  onSave: (patch: CredentialPatch) => Promise<void>;
}) {
  const [label, setLabel] = useState(credential.label);
  const [adminId, setAdminId] = useState(credential.adminCredentialId ?? "");
  const [balance, setBalance] = useState({
    amount: credential.statedBalance?.amount ?? "",
    on: credential.statedBalance?.on ?? today(),
  });
  const assignable =
    credential.kind === "api_key" &&
    (adminKeys.length > 0 || Boolean(credential.adminCredentialId));
  const [network, setNetwork] = useState(credential.tailnetId ?? "");
  const [proxyUrl, setProxyUrl] = useState(credential.proxyUrl ?? "");
  const [secret, setSecret] = useState("");
  const [sourceFile, setSourceFile] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // Save waits for a selected file, or it would close with nothing to send.
  const [reading, setReading] = useState(false);
  // Only the latest selection may land; an earlier, slower read is dropped.
  const readGeneration = useRef(0);
  const fileInput = useRef<HTMLInputElement>(null);
  const descriptor = secretDescriptor(credential.provider, credential.kind);

  async function readFile(file: File | undefined) {
    if (!file) return;
    const generation = ++readGeneration.current;
    setError(null);
    setSecret("");
    setSourceFile(null);
    setReading(true);
    try {
      const text = await file.text();
      if (generation !== readGeneration.current) return;
      setSecret(text);
      setSourceFile(file.name);
    } catch {
      if (generation === readGeneration.current) setError(`Could not read ${file.name}.`);
    } finally {
      if (generation === readGeneration.current) setReading(false);
    }
  }

  async function save() {
    const trimmed = label.trim();
    if (!trimmed) {
      setError("The name cannot be empty.");
      return;
    }
    if (label !== credential.label && trimmed !== credential.label && !CREDENTIAL_NAME_PATTERN.test(trimmed)) {
      setError(CREDENTIAL_NAME_RULE);
      return;
    }
    if (sourceFile && !secret) {
      setError(`${sourceFile} is empty.`);
      return;
    }
    if (secret && secret.length < MIN_CREDENTIAL_LENGTH) {
      setError(SHORT_SECRET);
      return;
    }
    const balanceProblem = balanceError(balance.amount, balance.on);
    if (balanceProblem) {
      setError(balanceProblem);
      return;
    }
    const stated = statedFrom(balance.amount, balance.on);
    const balanceChanged =
      stated?.amount !== credential.statedBalance?.amount ||
      (stated !== null && stated.on !== credential.statedBalance?.on);
    if (
      credential.kind === "api_proxy" &&
      (!proxyUrl.trim() || ((proxyUrl.trim() !== credential.proxyUrl || network !== (credential.tailnetId ?? "")) && !secret))
    ) {
      setError("Enter the proxy URL and its key to change destinations.");
      return;
    }
    const patch: CredentialPatch = {
      ...(credential.kind === "api_proxy" && secret ? { proxyUrl: proxyUrl.trim(), tailnetId: network || null } : {}),
      ...(label !== credential.label && trimmed !== credential.label
        ? { label: trimmed }
        : {}),
      ...(secret ? { secret } : {}),
      ...(adminId !== (credential.adminCredentialId ?? "")
        ? { adminCredentialId: adminId || null }
        : {}),
      ...(credential.kind === "admin_key" && balanceChanged
        ? { statedBalance: stated }
        : {}),
    };
    if (Object.keys(patch).length === 0) {
      onClose();
      return;
    }
    const submittedSecret = secret;
    // Cleared before the await, as the add form does: the request closure is
    // the only remaining reference.
    setSecret("");
    setSourceFile(null);
    if (fileInput.current) fileInput.current.value = "";
    setBusy(true);
    setError(null);
    try {
      await onSave(patch);
      onClose();
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "Could not save it.";
      setError(
        submittedSecret ? message.split(submittedSecret).join("[redacted]") : message,
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="grid gap-2.5 bg-panel px-3 py-3">
      <div className="flex flex-wrap items-center gap-1.5">
        <EntityChip kind="provider" value={credential.provider}>
          {providerLabel(credential.provider)}
        </EntityChip>
        <Chip>{KIND_LABEL[credential.kind]}</Chip>
      </div>

      {credential.kind === "admin_key" ? (
        <BalanceField
          provider={providerLabel(credential.provider)}
          amount={balance.amount}
          on={balance.on}
          fieldClass={FIELD}
          onChange={(amount, on) => setBalance({ amount, on })}
        />
      ) : null}

      {assignable ? (
        <AdminKeyField
          adminKeys={adminKeys}
          value={adminId}
          onChange={setAdminId}
          missing={
            credential.adminCredentialId &&
            !adminKeys.some((admin) => admin.id === credential.adminCredentialId)
              ? credential.adminCredentialId
              : undefined
          }
        />
      ) : null}

      <label className="grid gap-1">
        <span className="font-mono text-[10.5px] text-faint">name</span>
        <input
          aria-label="credential label"
          className={FIELD}
          maxLength={MAX_CREDENTIAL_LABEL_LENGTH}
          value={label}
          onChange={(e) => setLabel(e.target.value)}
        />
      </label>

      {credential.kind === "api_proxy" ? (
        <ProxyFields network={network} onNetwork={setNetwork} url={proxyUrl} secret={secret} onUrl={setProxyUrl} onSecret={setSecret} />
      ) : (
        <div className="grid gap-1">
          <span className="font-mono text-[10.5px] text-faint">
            {descriptor.hint} (leave blank to keep the current one)
          </span>
          {descriptor.entry === "file" ? (
            <div className="flex items-center gap-2">
              <input
                ref={fileInput}
                type="file"
                aria-label="replacement file"
                accept={descriptor.accept}
                className="text-[11.5px] text-muted file:mr-2 file:rounded-[var(--radius)] file:border file:border-border file:bg-elev file:px-2 file:py-1 file:text-[11.5px] file:text-text"
                onChange={(e) => void readFile(e.target.files?.[0])}
              />
              {sourceFile ? <Chip tone="ok">{sourceFile} loaded</Chip> : null}
            </div>
          ) : null}
          <textarea
            aria-label="replacement secret"
            autoComplete="off"
            rows={descriptor.entry === "file" ? 4 : 2}
            className="w-full resize-y rounded-[var(--radius)] border border-border bg-elev px-2 py-1.5 font-mono text-[11.5px] text-text outline-none focus:border-accent"
            value={secret}
            onChange={(e) => {
              // Typing supersedes a file still being read.
              readGeneration.current += 1;
              setReading(false);
              setSecret(e.target.value);
              setSourceFile(null);
            }}
          />
        </div>
      )}

      {error ? (
        <p
          role="alert"
          className="whitespace-pre-wrap rounded-[var(--radius)] border border-err bg-err-dim px-3 py-2.5 text-[12.5px] font-medium leading-relaxed text-err"
        >
          {error}
        </p>
      ) : null}

      <div className="flex items-center gap-2">
        <Button
          variant="primary"
          size="sm"
          onClick={() => void save()}
          disabled={busy || reading}
        >
          {busy ? "Saving…" : "Save"}
        </Button>
        <Button size="sm" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
      </div>
    </div>
  );
}

/** Explain which process receives this credential. */
function credentialHelp(kind: CredentialKind, selected: ProviderOption): string {
  if (kind === "admin_key") {
    return "Stored behind a reference and used only by Check usage to read billing. It never runs a model.";
  }
  if (kind === "api_proxy") {
    return "The gateway uses your proxy key. Each run gets a separate key scoped to its selected model.";
  }
  const names = (selected.taskSecretEnv ?? []).join(", ");
  const delivery = providerDelivery(selected.provider, [selected]);
  if (delivery === "service") {
    return "Stored behind a reference for external service integrations. It never runs models, starts machines, or enters job environments.";
  }
  const scope = "The task must be accepted, a curated benchmark, or your own work without unreviewed files from another contributor.";
  if (delivery === "task") {
    return `Stored behind a reference and given only to a task that declares ${names} without a default in your run. ${scope}`;
  }
  const usage = delivery === "compute"
    ? "Stored behind a reference and used to start a run's machines on your own account."
    : "Stored behind a reference and injected into runs as environment variables.";
  if (!names) return usage;
  return `${usage} It is also given to a task that declares ${names} without a default in your run. ${scope}`;
}

function AddCredentialForm({
  instanceId,
  options,
  adminKeys,
  onCancel,
  onSubmit,
}: {
  instanceId: string;
  options: readonly ProviderOption[];
  /** Every live admin key; the form offers the selected provider's. */
  adminKeys: readonly Credential[];
  onCancel: () => void;
  onSubmit: (draft: CredentialDraft) => Promise<void>;
}) {
  /**
   * Both selections are *overrides*, null until the user makes one, and the
   * effective provider/kind are derived from `options` on every render.
   *
   * Capturing them in state at mount looked equivalent and was not: the roster
   * is a separate query, so a form opened before it resolves mounted with
   * `options` empty, captured an empty kind, and then stayed on the "nothing to
   * add" branch permanently even once the roster arrived. Deriving means late
   * options simply populate, with no effect and no setState-in-render.
   */
  const [network, setNetwork] = useState("");
  const [proxyUrl, setProxyUrl] = useState("");
  const [chosenProvider, setChosenProvider] = useState<string | null>(null);
  const [chosenKind, setChosenKind] = useState<CredentialKind | null>(null);
  // Null until picked: one admin key for the provider is then preselected.
  const [chosenAdmin, setChosenAdmin] = useState<string | null>(null);
  const [balance, setBalance] = useState({ amount: "", on: today() });

  const selected =
    options.find((option) => option.provider === chosenProvider) ?? options[0];
  // A kind that the newly-selected provider does not advertise falls back to
  // its first, so the pair on screen is always one the server would accept.
  const kind =
    chosenKind && selected?.kinds.includes(chosenKind)
      ? chosenKind
      : selected?.kinds[0];

  const [label, setLabel] = useState("");
  const [secret, setSecret] = useState("");
  const [sourceFile, setSourceFile] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);

  if (!selected || !kind) {
    return (
      <div className="border-b border-border-soft bg-panel px-3 py-3">
        <p className="text-[12.5px] leading-relaxed text-muted">
          The server advertises no credential-backed harness, so there is
          nothing to add yet.
        </p>
        {/* Deliberately not a hardcoded fallback list: offering a provider the
            server would refuse is worse than offering none. */}
        <p className="mt-1 text-[11px] leading-relaxed text-faint">
          Provider options come from the server registry. If this is unexpected,
          check that <code className="font-mono">GET /settings/credential-options</code> is reachable.
        </p>
        <Button className="mt-2.5" size="sm" onClick={onCancel}>
          Cancel
        </Button>
      </div>
    );
  }

  const descriptor = secretDescriptor(selected.provider, kind);
  const tooShort = secret.length > 0 && secret.length < MIN_CREDENTIAL_LENGTH;
  const providerAdmins =
    kind === "api_key" && selected.kinds.includes("admin_key")
      ? adminKeys.filter((admin) => admin.provider === selected.provider)
      : [];
  const adminId =
    chosenAdmin !== null &&
    (chosenAdmin === "" || providerAdmins.some((admin) => admin.id === chosenAdmin))
      ? chosenAdmin
      : providerAdmins.length === 1
        ? providerAdmins[0].id
        : "";

  function selectProvider(next: string) {
    setChosenProvider(next);
    setNetwork(""); setProxyUrl("");
    setChosenAdmin(null);
    // Clearing the kind override re-derives it from the new provider's own
    // list, which is why there is no snap-to-valid branch here any more.
    setChosenKind(null);
    setSecret("");
    setSourceFile(null);
    setBalance({ amount: "", on: today() });
    setError(null);
  }

  async function readFile(file: File | undefined) {
    if (!file) return;
    setError(null);
    try {
      // Read in the browser and drop straight into the secret field. The file
      // never reaches TanStack, localStorage, or any request but the one that
      // stores it.
      setSecret(await file.text());
      setSourceFile(file.name);
    } catch {
      setError(`Could not read ${file.name}.`);
    }
  }

  async function submit() {
    if (kind === "api_proxy" && !proxyUrl.trim()) {
      setError("Enter the HTTPS URL of your API proxy.");
      return;
    }
    if (secret.length < MIN_CREDENTIAL_LENGTH) {
      setError(SHORT_SECRET);
      return;
    }
    if (label.trim() && !CREDENTIAL_NAME_PATTERN.test(label.trim())) {
      setError(CREDENTIAL_NAME_RULE);
      return;
    }
    const balanceProblem =
      kind === "admin_key" ? balanceError(balance.amount, balance.on) : null;
    if (balanceProblem) {
      setError(balanceProblem);
      return;
    }
    const stated = kind === "admin_key" ? statedFrom(balance.amount, balance.on) : null;
    setBusy(true);
    setError(null);
    const submittedSecret = secret;
    // Clear browser-owned state before the network await. The request closure
    // is the only remaining reference and TanStack never receives this draft.
    setSecret("");
    setSourceFile(null);
    if (fileInput.current) fileInput.current.value = "";
    try {
      await onSubmit({
        provider: selected.provider,
        kind,
        // Blank is left out: the server names it after the provider, and
        // numbers the name when this person already has that one.
        ...(label.trim() ? { label: label.trim() } : {}),
        secret: submittedSecret,
        ...(kind === "api_proxy" ? { proxyUrl: proxyUrl.trim(), ...(network ? { tailnetId: network } : {}) } : {}),
        ...(adminId ? { adminCredentialId: adminId } : {}),
        ...(stated ? { statedBalance: stated } : {}),
      });
      setLabel("");
      setBalance({ amount: "", on: today() });
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "Could not store it.";
      // Verbatim, minus any echo of what was just typed. The server's refusal
      // names the mistake and the command that fixes it; paraphrasing it here
      // would replace the one useful sentence with a worse one.
      setError(message.split(submittedSecret).join("[redacted]"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="border-b border-border-soft bg-panel px-3 py-3">
      <div className="grid gap-2.5 sm:grid-cols-2">
        <label className="grid gap-1">
          <span className="font-mono text-[10.5px] text-faint">provider</span>
          <select
            id={`${instanceId}-provider`}
            className={FIELD}
            value={selected.provider}
            onChange={(e) => selectProvider(e.target.value)}
          >
            {options.map((option) => (
              <option key={option.provider} value={option.provider}>
                {option.label}
              </option>
            ))}
          </select>
        </label>

        <label className="grid gap-1">
          <span className="font-mono text-[10.5px] text-faint">kind</span>
          <select
            id={`${instanceId}-kind`}
            className={FIELD}
            value={kind}
            onChange={(e) => {
              setChosenKind(e.target.value as CredentialKind);
              setNetwork(""); setProxyUrl("");
              setSecret("");
              setSourceFile(null);
            }}
          >
            {selected.kinds.map((value) => (
              <option key={value} value={value}>
                {KIND_LABEL[value]}
              </option>
            ))}
          </select>
        </label>
      </div>

      {kind === "admin_key" ? (
        <div className="mt-2.5">
          <BalanceField
            provider={providerLabel(selected.provider)}
            amount={balance.amount}
            on={balance.on}
            fieldClass={FIELD}
            onChange={(amount, on) => setBalance({ amount, on })}
          />
        </div>
      ) : null}

      {providerAdmins.length > 0 ? (
        <div className="mt-2.5">
          <AdminKeyField
            adminKeys={providerAdmins}
            value={adminId}
            onChange={setChosenAdmin}
          />
        </div>
      ) : null}

      <label className="mt-2.5 grid gap-1">
        <span className="font-mono text-[10.5px] text-faint">name (lowercase letters, numbers, underscores)</span>
        <input
          id={`${instanceId}-label`}
          className={FIELD}
          maxLength={MAX_CREDENTIAL_LABEL_LENGTH}
          value={label}
          placeholder="work_subscription"
          onChange={(e) => setLabel(e.target.value)}
        />
      </label>

      {kind === "api_proxy" ? (
        <ProxyFields network={network} onNetwork={setNetwork} url={proxyUrl} secret={secret} onUrl={setProxyUrl} onSecret={setSecret} />
      ) : (
        <div className="mt-2.5 grid gap-1">
          <label
            className="font-mono text-[10.5px] text-faint"
            htmlFor={`${instanceId}-secret`}
          >
            {descriptor.hint}
          </label>
          {descriptor.entry === "file" ? (
            <div className="flex items-center gap-2">
              <input
                ref={fileInput}
                id={`${instanceId}-file`}
                type="file"
                aria-label="credential file"
                accept={descriptor.accept}
                className="text-[11.5px] text-muted file:mr-2 file:rounded-[var(--radius)] file:border file:border-border file:bg-elev file:px-2 file:py-1 file:text-[11.5px] file:text-text"
                onChange={(e) => void readFile(e.target.files?.[0])}
              />
              {sourceFile ? (
                <Chip tone="ok">{sourceFile} loaded</Chip>
              ) : (
                <span className="font-mono text-[10.5px] text-faint">
                  or paste below
                </span>
              )}
            </div>
          ) : null}
          <textarea
            id={`${instanceId}-secret`}
            aria-label="credential secret"
            rows={descriptor.entry === "file" ? 4 : 2}
            className={cn(
              "w-full resize-y rounded-[var(--radius)] border bg-elev px-2 py-1.5 font-mono text-[11.5px] text-text outline-none focus:border-accent",
              tooShort ? "border-warn" : "border-border",
            )}
            value={secret}
            onChange={(e) => {
              setSecret(e.target.value);
              setSourceFile(null);
            }}
          />
        </div>
      )}

      {error ? (
        <p
          role="alert"
          className="mt-2.5 whitespace-pre-wrap rounded-[var(--radius)] border border-err bg-err-dim px-3 py-2.5 text-[12.5px] font-medium leading-relaxed text-err"
        >
          {error}
        </p>
      ) : null}

      <p className="mt-2 text-[11px] leading-relaxed text-faint">
        {credentialHelp(kind, selected)}{" "}
        It is never shown again — not to you, not to an admin.
      </p>

      <div className="mt-2.5 flex items-center gap-2">
        <Button variant="primary" size="sm" onClick={() => void submit()} disabled={busy}>
          {busy ? "Storing…" : "Store credential"}
        </Button>
        <Button size="sm" onClick={onCancel} disabled={busy}>
          Cancel
        </Button>
      </div>
    </div>
  );
}
