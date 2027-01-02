"use client";

/**
 * Self-hosted model servers (ticket 144, ADR-0006). Renders no secret but the
 * create call's connector config; status and judge state are the server's word.
 */

import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { TerminalBlock } from "@/components/ui/terminal-block";
import { Chip, Glyph } from "@/components/ui/chip";
import { ModelSamplingForm } from "@/components/model-sampling-form";
import { ModelSettingsForm } from "@/components/model-settings-form";
import type {
  AgentVerdict,
  EndpointAccess,
  EndpointConnector,
  EndpointDraft,
  EndpointModel,
  EndpointPatch,
  ModelEndpoint,
} from "@/contracts";
import {
  ACCESS_LABEL,
  LOCAL_PORT_PRESETS,
  SERVER_KIND_LABEL,
  needsQuantization,
  capabilityChips,
  copyText,
  lastSeenNote,
  probeReasonLabel,
  serverKindLabel,
  statusPresentation,
} from "@/lib/self-hosted";
import { cn } from "@/lib/utils";

import type { ModuleProps } from "../types";
import type { SelfHostedServersConfig } from "./manifest";

type Props = ModuleProps<
  SelfHostedServersConfig,
  "endpoints" | "agentRoster",
  | "endpoints.listRevoked"
  | "endpoints.create"
  | "endpoints.revoke"
  | "endpoints.update"
  | "endpoints.refresh"
  | "endpoints.certifyJudge"
  | "endpoints.declareQuantization"
  | "endpoints.setSampling"
  | "endpoints.load"
  | "endpoints.unload"
  | "endpoints.loadProgress"
>;

const FIELD =
  "h-7 w-full rounded-[var(--radius)] border border-border bg-elev px-2 text-[12.5px] text-text outline-none focus:border-accent";

/** How long a copy result stays on the button before it reads "copy" again. */
const COPY_NOTICE_MS = 6_000;

export default function SelfHostedServers({
  instanceId,
  config,
  data,
  actions,
}: Props) {
  const [adding, setAdding] = useState(false);
  const loadHistory = actions["endpoints.listRevoked"];
  const [history, setHistory] = useState<{
    load: typeof loadHistory;
    rows: readonly ModelEndpoint[];
    loading?: boolean;
    error?: string;
  }>();
  const currentHistory = history?.load === loadHistory ? history : undefined;
  if (history && !currentHistory) setHistory(undefined);
  const showRevoked = !!currentHistory && !currentHistory.error;
  const historyLoading = currentHistory?.loading === true;
  const [localRevocations, setLocalRevocations] = useState<{
    load: typeof loadHistory;
    ids: ReadonlySet<string>;
  }>(/** Keep completed DELETEs until this owner's live list catches up. */ () => ({ load: loadHistory, ids: new Set() }));
  const endpointIds = new Set(data.endpoints.map(/** Retire a local revoke once its row leaves the authorized list. */ (endpoint) => endpoint.id));
  const localRevokedIds = new Set(localRevocations.load === loadHistory
    ? [...localRevocations.ids].filter(/** Retain only rows still present in this owner's delayed feed. */ (id) => endpointIds.has(id))
    : []);
  // Review finding (move this reset out of render), left as is: it matches the
  // history scope adjustment above, so a replacement owner does not paint the
  // previous owner's hidden row.
  if (localRevocations.load !== loadHistory || localRevokedIds.size !== localRevocations.ids.size) {
    setLocalRevocations({ load: loadHistory, ids: localRevokedIds });
  }
  const [busy, setBusy] = useState<ReadonlySet<string>>(() => new Set());
  const [error, setError] = useState<{ key: string; message: string } | null>(null);

  const revoked = currentHistory?.rows ?? [];
  const revokedIds = new Set([...localRevokedIds, ...revoked.map(/** History can also identify a delayed live copy. */ (row) => row.id)]);
  const live = data.endpoints.filter(/** A deleted display may still be in the previous Zero snapshot. */
    (endpoint) => !endpoint.revokedAt && !revokedIds.has(endpoint.id));
  const shown = showRevoked ? [...live, ...revoked].sort(/** Preserve the inventory's oldest-first order across both feeds. */
    (left, right) => Date.parse(left.createdAt) - Date.parse(right.createdAt) || left.id.localeCompare(right.id)) : live;
  const displayedErrors = [currentHistory?.error, error?.message];

  /** Request history only on an explicit show click and reject late results from an old scope. */
  async function toggleHistory() {
    if (showRevoked) { setHistory(undefined); return; }
    setHistory({ load: loadHistory, rows: [], loading: true });
    try {
      const rows = await loadHistory();
      setHistory(/** Keep revocations completed while this owner’s history GET was in flight. */ (current) => {
        if (current?.load !== loadHistory) return current;
        const merged = new Map(rows?.map(/** Index the history snapshot by endpoint. */ (row) => [row.id, row]));
        for (const row of current.rows) merged.set(row.id, row);
        return { load: loadHistory, rows: [...merged.values()] };
      });
    } catch (caught) {
      setHistory(/** Old-owner failures cannot change the current inventory. */ (current) =>
        current?.load === loadHistory ? { load: loadHistory, rows: [], error: caught instanceof Error ? caught.message : "History could not be read." } : current);
    }
  }

  /** Update the open history from the DELETE response and leave history GETs to the show control. */
  async function revokeEndpoint(endpointId: string) {
    const revokedEndpoint = await actions["endpoints.revoke"](endpointId);
    if (!revokedEndpoint) return;
    setLocalRevocations(/** A late DELETE cannot suppress a replacement owner's row. */ (current) =>
      current.load === loadHistory
        ? { load: loadHistory, ids: new Set(current.ids).add(revokedEndpoint.id) }
        : current);
    setHistory(/** A completed DELETE can update only this owner's open history. */ (current) =>
      current?.load === loadHistory && !current.error
        ? {
            ...current,
            rows: [...current.rows.filter(/** Keep one row per endpoint. */ (row) => row.id !== revokedEndpoint.id), revokedEndpoint],
          }
        : current);
  }
  const provenHarnesses = data.agentRoster
    .filter((agent) => agent.routing.selfHostedSmokeProven)
    .map((agent) => agent.name);

  // One set of in-flight keys: two rows' actions never re-enable or clear
  // each other, and a repeated click on the same key is a no-op.
  async function act(key: string, work: () => Promise<void>) {
    if (busy.has(key)) return;
    setBusy((keys) => new Set(keys).add(key));
    setError((current) => (current?.key === key ? null : current));
    try {
      await work();
    } catch (caught) {
      setError({
        key,
        message: caught instanceof Error ? caught.message : "The request failed.",
      });
    } finally {
      setBusy((keys) => {
        const next = new Set(keys);
        next.delete(key);
        return next;
      });
    }
  }

  return (
    <div data-docs-target="settings-credentials-endpoints" tabIndex={-1}>
      <header className="flex flex-wrap items-center gap-2.5 border-b border-border-soft px-3 py-3">
        <span className="section-label">Self-hosted servers</span>
        <Chip>{live.length}</Chip>
        <div className="flex-1" />
        <Button
          variant="ghost"
          size="sm"
          aria-pressed={showRevoked}
          disabled={historyLoading}
          onClick={/** Open or close the requested history. */ () => void toggleHistory()}
        >
          {historyLoading ? "Loading revoked…" : showRevoked ? `Hide revoked (${revoked.length})` : "Show revoked"}
        </Button>
        {config.allowAdd ? (
          <Button
            variant={adding ? "ghost" : "primary"}
            size="sm"
            onClick={() => setAdding((v) => !v)}
          >
            {adding ? "Close" : "+ Add server"}
          </Button>
        ) : null}
      </header>

      <p className="border-b border-border-soft bg-elev px-3 py-2 text-[11.5px] leading-relaxed text-muted">
        Run trials against models served from your own hardware — LM Studio,
        Ollama, vLLM, or a LiteLLM proxy. The platform gateway routes every
        harness to your server; model calls cost{" "}
        <b className="font-medium text-text">$0</b> and compute is metered as
        usual.{" "}
        <ProvenHarnessesNote harnesses={provenHarnesses} roster={data.agentRoster} />
      </p>

      {adding && config.allowAdd ? (
        <AddServerDrawer
          instanceId={instanceId}
          onCancel={() => setAdding(false)}
          onCreate={(draft) => actions["endpoints.create"](draft)}
          onRefresh={(endpointId) => actions["endpoints.refresh"](endpointId)}
        />
      ) : null}

      {displayedErrors.map(/** History and a live action can fail independently. */ (message, index) => message ? (
        <p
          key={index}
          role="alert"
          className="mx-3 mt-2.5 whitespace-pre-wrap rounded-[var(--radius)] border border-err bg-err-dim px-3 py-2.5 text-[12.5px] font-medium leading-relaxed text-err"
        >
          {message}
        </p>
      ) : null)}

      {shown.map((endpoint) => (
        <EndpointRow
          key={endpoint.id}
          endpoint={endpoint}
          allowRevoke={config.allowRevoke}
          busy={busy}
          onRefresh={() =>
            void act(`refresh:${endpoint.id}`, () =>
              actions["endpoints.refresh"](endpoint.id),
            )
          }
          onRevoke={() =>
            void act(`revoke:${endpoint.id}`, /** Revoke and update any open history. */ () => revokeEndpoint(endpoint.id))
          }
          onEdit={(patch) =>
            void act(`edit:${endpoint.id}`, () =>
              actions["endpoints.update"](endpoint.id, patch),
            )
          }
          onCertify={(alias) =>
            void act(`certify:${alias}`, () =>
              actions["endpoints.certifyJudge"](endpoint.id, alias),
            )
          }
          onDeclare={(alias, value) =>
            void act(`declare:${alias}`, () =>
              actions["endpoints.declareQuantization"](endpoint.id, alias, value),
            )
          }
          onLoad={actions["endpoints.load"]}
          onUnload={actions["endpoints.unload"]}
          onLoadProgress={actions["endpoints.loadProgress"]}
          onSetSampling={async (endpointId, alias, sampling) => {
            // The row may be gone once the list re-reads, so the card keeps the reason.
            const key = `sampling:${alias}`;
            setError((current) => (current?.key === key ? null : current));
            try {
              await actions["endpoints.setSampling"](endpointId, alias, sampling);
            } catch (caught) {
              setError({
                key,
                message: caught instanceof Error ? caught.message : "The request failed.",
              });
              throw caught;
            }
          }}
        />
      ))}

      {shown.length === 0 && !adding && !historyLoading ? (
        <div className="grid place-items-center gap-2 px-3 py-10 text-center">
          <div className="text-[24px] opacity-35">⌂</div>
          <p className="max-w-[360px] text-[12.5px] leading-relaxed text-faint">
            No servers registered. Add one to run benchmarks against the open
            models on your own machine and track how close they are getting.
          </p>
        </div>
      ) : null}
    </div>
  );
}

function ProvenHarnessesNote({
  harnesses,
  roster,
}: {
  harnesses: readonly string[];
  roster: readonly AgentVerdict[];
}) {
  if (roster.length === 0) return null;
  if (harnesses.length === 0) {
    return (
      <span>
        No harness has a retained self-hosted proof on this deployment yet, so
        these models cannot be selected for a run until the operator records
        one.
      </span>
    );
  }
  return (
    <span>
      Runnable with{" "}
      <span className="font-mono text-text">{harnesses.join(", ")}</span>.
    </span>
  );
}

/* ── one server ───────────────────────────────────────────────────────── */

function EndpointRow({
  endpoint,
  allowRevoke,
  busy,
  onRefresh,
  onRevoke,
  onEdit,
  onCertify,
  onDeclare,
  onLoad,
  onUnload,
  onLoadProgress,
  onSetSampling,
}: {
  endpoint: ModelEndpoint;
  allowRevoke: boolean;
  busy: ReadonlySet<string>;
  onRefresh: () => void;
  onRevoke: () => void;
  onEdit: (patch: EndpointPatch) => void;
  onCertify: (alias: string) => void;
  onDeclare: (alias: string, value: string | null) => void;
  onLoad: Props["actions"]["endpoints.load"];
  onUnload: Props["actions"]["endpoints.unload"];
  onLoadProgress: Props["actions"]["endpoints.loadProgress"];
  onSetSampling: Props["actions"]["endpoints.setSampling"];
}) {
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState(false);
  const revoked = Boolean(endpoint.revokedAt);
  const status = statusPresentation(endpoint.status);
  const seen = lastSeenNote(endpoint.lastSeenAt)
    ?? (endpoint.access === "relay" && endpoint.status === "connected" ? "seen recently" : null);
  const kindGlyph = (endpoint.serverKind ?? "??").slice(0, 2).toUpperCase();

  return (
    <div
      className={cn(
        "border-b border-border-soft px-3 py-2.5",
        revoked && "opacity-60",
      )}
    >
      <div className="flex items-center gap-2.5">
        <Glyph tone={endpoint.status === "connected" ? "accent" : "faint"} size="lg">
          {kindGlyph}
        </Glyph>
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span className="truncate text-[12.5px]">{endpoint.label}</span>
            <span className="shrink-0 font-mono text-[10.5px] text-faint">
              {endpoint.access === "relay"
                ? `relay port ${endpoint.relayPort ?? "?"}`
                : endpoint.publicUrl}
            </span>
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-1.5">
            <Chip tone="neutral">{serverKindLabel(endpoint.serverKind)}</Chip>
            <Chip tone="neutral">{ACCESS_LABEL[endpoint.access]}</Chip>
            <Chip tone={status.tone}>{status.label}</Chip>
            {endpoint.anthropicDialect ? <Chip tone="model">/v1/messages</Chip> : null}
            {endpoint.hasUpstreamKey ? <Chip tone="neutral">server token</Chip> : null}
            <span className="font-mono text-[10.5px] text-faint">
              {endpoint.models.length}{" "}
              {endpoint.models.length === 1 ? "model" : "models"}
            </span>
            {seen ? <Chip tone={status.tone}>{seen}</Chip> : null}
          </div>
          {endpoint.probeReason ? (
            <p className="mt-1 text-[11px] text-warn">
              last probe failed:{" "}
              {probeReasonLabel(endpoint.probeReason, endpoint.hasUpstreamKey)}
            </p>
          ) : null}
        </div>
        {!revoked ? (
          <Button
            variant="ghost"
            size="sm"
            onClick={onRefresh}
            disabled={busy.has(`refresh:${endpoint.id}`)}
            aria-label={
              busy.has(`refresh:${endpoint.id}`)
                ? `Probing models for ${endpoint.label}`
                : `Refresh models for ${endpoint.label}`
            }
          >
            {busy.has(`refresh:${endpoint.id}`) ? "Probing…" : "Refresh models"}
          </Button>
        ) : null}
        {endpoint.models.length > 0 ? (
          <Button
            variant="ghost"
            size="sm"
            aria-expanded={open}
            onClick={() => setOpen((v) => !v)}
          >
            {open ? "Hide models" : "Models"}
          </Button>
        ) : null}
        {allowRevoke && !revoked ? (
          <Button
            variant="ghost"
            size="sm"
            aria-expanded={editing}
            onClick={() => setEditing((v) => !v)}
          >
            {editing ? "Close" : "Edit"}
          </Button>
        ) : null}
        {allowRevoke && !revoked ? (
          <Button
            variant="danger"
            size="sm"
            onClick={onRevoke}
            disabled={busy.has(`revoke:${endpoint.id}`)}
          >
            Revoke
          </Button>
        ) : null}
      </div>

      {editing ? (
        <EditServerForm
          endpoint={endpoint}
          busy={busy.has(`edit:${endpoint.id}`)}
          onCancel={() => setEditing(false)}
          onSave={(patch) => {
            setEditing(false);
            onEdit(patch);
          }}
        />
      ) : null}

      {open ? (
        <ul className="mt-2 grid gap-1.5" aria-label={`${endpoint.label} models`}>
          {endpoint.models.map((model) => (
            <ModelRow
              key={model.gatewayAlias}
              model={model}
              revoked={revoked}
              busy={busy.has(`certify:${model.gatewayAlias}`)}
              declaring={busy.has(`declare:${model.gatewayAlias}`)}
              onCertify={() => onCertify(model.gatewayAlias)}
              onDeclare={(value) => onDeclare(model.gatewayAlias, value)}
              endpointId={endpoint.id}
              onLoad={onLoad}
              onUnload={onUnload}
              onLoadProgress={onLoadProgress}
              onSetSampling={onSetSampling}
            />
          ))}
        </ul>
      ) : null}
    </div>
  );
}

function ModelRow({
  model,
  revoked,
  busy,
  declaring,
  onCertify,
  onDeclare,
  endpointId,
  onLoad,
  onUnload,
  onLoadProgress,
  onSetSampling,
}: {
  model: EndpointModel;
  revoked: boolean;
  busy: boolean;
  declaring: boolean;
  onCertify: () => void;
  onDeclare: (value: string | null) => void;
  endpointId: string;
  onLoad: Props["actions"]["endpoints.load"];
  onUnload: Props["actions"]["endpoints.unload"];
  onLoadProgress: Props["actions"]["endpoints.loadProgress"];
  onSetSampling: Props["actions"]["endpoints.setSampling"];
}) {
  const [declared, setDeclared] = useState("");
  const canDeclare = !revoked && needsQuantization(model);
  const wasDeclared = !revoked && model.quantizationSource === "declared";
  return (
    <li className="flex items-center gap-2 rounded-[var(--radius)] bg-elev px-2 py-1.5">
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <span className="truncate text-[12px]">{model.displayName}</span>
          <span className="shrink-0 font-mono text-[10.5px] text-faint">
            {model.gatewayAlias}
          </span>
        </div>
        <div className="mt-1 flex flex-wrap items-center gap-1.5">
          {capabilityChips(model).map((chip) => (
            <Chip key={chip.label} tone={chip.tone}>
              {chip.label}
            </Chip>
          ))}
          {model.judgeCertified ? (
            <Chip tone="ok">judge certified</Chip>
          ) : model.judgeCertificationReason ? (
            <Chip tone="err" title={model.judgeCertificationReason}>
              judge failed
            </Chip>
          ) : null}
        </div>
        {!model.judgeCertified && model.judgeCertificationReason ? (
          <p className="mt-1 font-mono text-[10.5px] text-warn">
            {model.judgeCertificationReason}
          </p>
        ) : null}
        {canDeclare ? (
          <form
            className="mt-1 flex items-center gap-1.5"
            aria-label={`Declare quantization for ${model.displayName}`}
            onSubmit={(event) => {
              event.preventDefault();
              const value = declared.trim();
              if (value) onDeclare(value);
            }}
          >
            <input
              aria-label="Quantization"
              className="h-6 w-36 rounded-sm border border-border bg-bg px-1.5 font-mono text-[10.5px]"
              placeholder="e.g. UD-IQ1_M"
              value={declared}
              onChange={(event) => setDeclared(event.target.value)}
              disabled={declaring}
            />
            <Button
              type="submit"
              variant="ghost"
              size="sm"
              disabled={declaring || !declared.trim()}
            >
              {declaring ? "Saving…" : "Declare"}
            </Button>
          </form>
        ) : null}
        {wasDeclared ? (
          <Button
            variant="ghost"
            size="sm"
            className="mt-1"
            onClick={() => onDeclare(null)}
            disabled={declaring}
          >
            {declaring ? "Clearing…" : "Clear declared quantization"}
          </Button>
        ) : null}
        {!revoked && !model.loadOptions && model.samplingFields?.length ? (
          <div className="mt-1.5 rounded-[var(--radius)] border border-border-soft bg-bg p-1.5">
            <ModelSamplingForm
              endpointId={endpointId}
              model={model}
              onSave={onSetSampling}
            />
          </div>
        ) : null}
        {!revoked && model.loadOptions ? (
          <div className="mt-1.5 rounded-[var(--radius)] border border-border-soft bg-bg p-1.5">
            <ModelSettingsForm
              onSave={onSetSampling}
              key={`${endpointId}:${model.gatewayAlias}`}
              endpointId={endpointId}
              model={model}
              onLoad={onLoad}
              onUnload={onUnload}
              onLoadProgress={onLoadProgress}
              // Load actions refresh cached endpoint metadata before returning.
              onLoaded={() => {}}
            />
          </div>
        ) : null}
      </div>
      {!revoked && !model.judgeCertified ? (
        <Button variant="ghost" size="sm" onClick={onCertify} disabled={busy}>
          {busy ? "Certifying…" : "Certify as judge"}
        </Button>
      ) : null}
    </li>
  );
}

/* ── edit in place ─────────────────────────────────────────────────────── */

function EditServerForm({
  endpoint,
  busy,
  onCancel,
  onSave,
}: {
  endpoint: ModelEndpoint;
  busy: boolean;
  onCancel: () => void;
  onSave: (patch: EndpointPatch) => void;
}) {
  const [label, setLabel] = useState(endpoint.label);
  const [publicUrl, setPublicUrl] = useState(endpoint.publicUrl ?? "");
  const [token, setToken] = useState("");
  const [clearToken, setClearToken] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const isPublicUrl = endpoint.access === "public_url";

  function save() {
    const trimmedLabel = label.trim();
    if (!trimmedLabel) {
      setError("The label cannot be empty.");
      return;
    }
    const trimmedUrl = publicUrl.trim();
    if (isPublicUrl && !trimmedUrl.startsWith("https://")) {
      setError("A public server must be reachable over https://.");
      return;
    }
    const changedUrl = isPublicUrl && trimmedUrl !== (endpoint.publicUrl ?? "");
    const tokenPatch: string | null | undefined = clearToken
      ? null
      : token || undefined;
    const patch: EndpointPatch = {
      ...(trimmedLabel !== endpoint.label ? { label: trimmedLabel } : {}),
      ...(changedUrl ? { publicUrl: trimmedUrl } : {}),
      ...(tokenPatch !== undefined ? { upstreamApiKey: tokenPatch } : {}),
    };
    if (Object.keys(patch).length === 0) {
      onCancel();
      return;
    }
    setError(null);
    onSave(patch);
  }

  return (
    <div className="mt-2 grid gap-2.5 rounded-[var(--radius)] border border-border-soft bg-panel px-3 py-3">
      <div className="grid gap-2.5 sm:grid-cols-2">
        <label className="grid gap-1">
          <span className="font-mono text-[10.5px] text-faint">label</span>
          <input
            className={FIELD}
            value={label}
            onChange={(e) => setLabel(e.target.value)}
          />
        </label>
        {isPublicUrl ? (
          <label className="grid gap-1">
            <span className="font-mono text-[10.5px] text-faint">https:// address</span>
            <input
              aria-label="public URL"
              className={FIELD}
              value={publicUrl}
              onChange={(e) => setPublicUrl(e.target.value)}
            />
          </label>
        ) : null}
      </div>

      <label className="grid gap-1">
        <span className="font-mono text-[10.5px] text-faint">
          new server token (leave blank to keep the current one)
        </span>
        <input
          aria-label="server token"
          type="password"
          autoComplete="off"
          className={FIELD}
          value={token}
          onChange={(e) => {
            setToken(e.target.value);
            if (e.target.value) setClearToken(false);
          }}
        />
      </label>

      <label className="flex items-center gap-1.5 text-[11.5px] text-muted">
        <input
          type="checkbox"
          aria-label="clear stored token"
          checked={clearToken}
          disabled={!endpoint.hasUpstreamKey}
          onChange={(e) => {
            setClearToken(e.target.checked);
            if (e.target.checked) setToken("");
          }}
        />
        clear stored token
      </label>

      {error ? (
        <p role="alert" className="text-[11.5px] font-medium text-err">
          {error}
        </p>
      ) : null}

      <div className="flex items-center gap-2">
        <Button variant="primary" size="sm" onClick={save} disabled={busy}>
          {busy ? "Saving…" : "Save"}
        </Button>
        <Button variant="ghost" size="sm" onClick={onCancel} disabled={busy}>
          Cancel
        </Button>
      </div>
    </div>
  );
}

/* ── the add drawer ───────────────────────────────────────────────────── */

function AddServerDrawer({
  instanceId,
  onCancel,
  onCreate,
  onRefresh,
}: {
  instanceId: string;
  onCancel: () => void;
  onCreate: (
    draft: EndpointDraft,
  ) => Promise<{ endpoint: ModelEndpoint; connector?: EndpointConnector } | undefined>;
  onRefresh: (endpointId: string) => Promise<void>;
}) {
  const [access, setAccess] = useState<EndpointAccess>("relay");
  const [label, setLabel] = useState("");
  const [port, setPort] = useState("1234");
  const [publicUrl, setPublicUrl] = useState("");
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [created, setCreated] = useState<{
    endpoint: ModelEndpoint;
    connector?: EndpointConnector;
  } | null>(null);

  async function submit() {
    const localPort = Number(port);
    if (access === "relay" && !(Number.isInteger(localPort) && localPort > 0 && localPort < 65536)) {
      setError("The local port must be a number between 1 and 65535.");
      return;
    }
    if (access === "public_url" && !publicUrl.startsWith("https://")) {
      setError("A public server must be reachable over https://.");
      return;
    }
    setBusy(true);
    setError(null);
    const submittedToken = token;
    // Clear the write-only token before the network await, as the credential
    // form does: the request closure is its last reference.
    setToken("");
    try {
      const result = await onCreate({
        access,
        ...(label.trim() ? { label: label.trim() } : {}),
        ...(access === "relay" ? { localPort } : { publicUrl: publicUrl.trim() }),
        ...(submittedToken ? { upstreamApiKey: submittedToken } : {}),
      });
      if (!result) {
        setError("Adding a server is not available for this viewer.");
        return;
      }
      setCreated(result);
      // A public server can be probed right away; a relay one only once the
      // connector dials in.
      if (access === "public_url") await onRefresh(result.endpoint.id);
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "Could not add it.";
      setError(
        submittedToken ? message.split(submittedToken).join("[redacted]") : message,
      );
    } finally {
      setBusy(false);
    }
  }

  if (created) {
    return (
      <div className="border-b border-border-soft bg-panel px-3 py-3">
        {created.connector ? (
          <ConnectorPanel
            instanceId={instanceId}
            endpoint={created.endpoint}
            connector={created.connector}
          />
        ) : (
          <p className="text-[12.5px] leading-relaxed text-muted">
            <b className="font-medium text-text">{created.endpoint.label}</b>{" "}
            registered. The platform probed it once; use{" "}
            <i>Refresh models</i> after loading new models.
          </p>
        )}
        <Button className="mt-2.5" variant="ghost" size="sm" onClick={onCancel}>
          Done
        </Button>
      </div>
    );
  }

  return (
    <div className="border-b border-border-soft bg-panel px-3 py-3">
      <div role="tablist" aria-label="How the platform reaches the server" className="flex gap-0.5">
        {(["relay", "public_url"] as const).map((option) => (
          <button
            key={option}
            type="button"
            role="tab"
            aria-selected={access === option}
            onClick={() => {
              setAccess(option);
              setError(null);
            }}
            className={cn(
              "rounded-md px-2.5 py-1 text-[12.5px] font-medium transition-colors duration-100",
              access === option
                ? "bg-elev2 text-text"
                : "text-muted hover:bg-elev hover:text-text",
            )}
          >
            {option === "relay" ? "Connect through the relay" : "Public HTTPS URL"}
          </button>
        ))}
      </div>

      <p className="mt-2 text-[11.5px] leading-relaxed text-muted">
        {access === "relay"
          ? "Keep the server on your machine. You download a small connector, run it with the config shown next, and the platform assigns the port it dials in on. Nothing on your network is exposed."
          : "You already publish the server at an https:// address (a reverse proxy, a tunnel). Protect it with a server token or authenticated proxy because the platform fetches it directly. Use the relay for a keyless runtime; private and local addresses are refused."}
      </p>

      <div className="mt-2.5 grid gap-2.5 sm:grid-cols-2">
        <label className="grid gap-1">
          <span className="font-mono text-[10.5px] text-faint">label</span>
          <input
            id={`${instanceId}-label`}
            className={FIELD}
            value={label}
            placeholder="workstation LM Studio"
            onChange={(e) => setLabel(e.target.value)}
          />
        </label>
        {access === "relay" ? (
          <label className="grid gap-1">
            <span className="font-mono text-[10.5px] text-faint">
              local port the server listens on
            </span>
            <div className="flex items-center gap-1.5">
              <input
                id={`${instanceId}-port`}
                aria-label="local port"
                className={FIELD}
                inputMode="numeric"
                value={port}
                onChange={(e) => setPort(e.target.value)}
              />
              <select
                aria-label="port preset"
                className={cn(FIELD, "w-auto")}
                value=""
                onChange={(e) => e.target.value && setPort(e.target.value)}
              >
                <option value="">preset…</option>
                {LOCAL_PORT_PRESETS.map((preset) => (
                  <option key={preset.kind} value={String(preset.port)}>
                    {SERVER_KIND_LABEL[preset.kind]} ({preset.port})
                  </option>
                ))}
              </select>
            </div>
          </label>
        ) : (
          <label className="grid gap-1">
            <span className="font-mono text-[10.5px] text-faint">https:// address</span>
            <input
              id={`${instanceId}-url`}
              aria-label="public URL"
              className={FIELD}
              value={publicUrl}
              placeholder="https://models.example.net"
              onChange={(e) => setPublicUrl(e.target.value)}
            />
          </label>
        )}
      </div>

      <label className="mt-2.5 grid gap-1">
        <span className="font-mono text-[10.5px] text-faint">
          server token (optional — LM Studio auth token, vLLM --api-key, LiteLLM key)
        </span>
        <input
          id={`${instanceId}-token`}
          aria-label="server token"
          type="password"
          autoComplete="off"
          className={FIELD}
          value={token}
          onChange={(e) => setToken(e.target.value)}
        />
      </label>

      {error ? (
        <p
          role="alert"
          className="mt-2.5 whitespace-pre-wrap rounded-[var(--radius)] border border-err bg-err-dim px-3 py-2.5 text-[12.5px] font-medium leading-relaxed text-err"
        >
          {error}
        </p>
      ) : null}

      <p className="mt-2 text-[11px] leading-relaxed text-faint">
        The token is stored behind a reference and sent only from the platform
        gateway to your server. It is never shown again.
      </p>

      <div className="mt-2.5 flex items-center gap-2">
        <Button variant="primary" size="sm" onClick={() => void submit()} disabled={busy}>
          {busy ? "Registering…" : access === "relay" ? "Get connector config" : "Register and probe"}
        </Button>
        <Button variant="ghost" size="sm" onClick={onCancel} disabled={busy}>
          Cancel
        </Button>
      </div>
    </div>
  );
}

/* ── the connector hand-off (shown once) ──────────────────────────────── */

function ConnectorPanel({
  instanceId,
  endpoint,
  connector,
}: {
  instanceId: string;
  endpoint: ModelEndpoint;
  connector: EndpointConnector;
}) {
  const [copied, setCopied] = useState<{ key: string; ok: boolean } | null>(null);
  const status = statusPresentation(endpoint.status);

  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(null), COPY_NOTICE_MS);
    return () => clearTimeout(timer);
  }, [copied]);

  async function copy(key: string, text: string) {
    setCopied({ key, ok: await copyText(text) });
  }

  // A refused clipboard write must never read as an unclicked button: the
  // token is rendered once.
  function copyLabel(key: string, idle: string, done: string) {
    if (copied?.key !== key) return idle;
    return copied.ok ? done : "copy failed";
  }

  return (
    <div className="grid gap-2.5">
      <div className="flex items-center gap-2">
        <span className="text-[12.5px]">
          <b className="font-medium text-text">{endpoint.label}</b> — relay port{" "}
          <span className="font-mono">{connector.assignedPort}</span> assigned
        </span>
        <Chip tone={status.tone}>{status.label}</Chip>
      </div>
      <p className="rounded-[var(--radius)] border border-warn bg-warn-dim px-3 py-2 text-[11.5px] leading-relaxed text-warn">
        This configuration contains your connector token and is shown once.
        Save it before closing; a lost token means revoking the server and
        adding it again.
      </p>
      {copied && !copied.ok ? (
        <p
          role="alert"
          className="rounded-[var(--radius)] border border-err bg-err-dim px-3 py-2 text-[11.5px] leading-relaxed text-err"
        >
          Copy failed — this browser refused the clipboard. Select the text
          below and copy it by hand.
        </p>
      ) : null}

      <ol className="grid gap-2 text-[12px] leading-relaxed text-muted">
        <li>
          <b className="font-medium text-text">1. Download the connector</b>{" "}
          (frp {connector.frpVersion}; verify the digest):
          <ul className="mt-1 grid gap-0.5">
            {connector.downloads.map((download) => (
              <li key={download.platform} className="font-mono text-[10.5px]">
                <a
                  className="text-accent underline-offset-2 hover:underline"
                  href={download.url}
                  rel="noreferrer"
                  target="_blank"
                >
                  {download.platform}
                </a>{" "}
                · sha256 {download.sha256.slice(0, 12)}…{" "}
                <button
                  type="button"
                  className="text-faint hover:text-text"
                  onClick={() => void copy(`sha:${download.platform}`, download.sha256)}
                >
                  {copyLabel(`sha:${download.platform}`, "copy digest", "copied")}
                </button>
              </li>
            ))}
          </ul>
        </li>
        <li>
          <b className="font-medium text-text">2. Save this as frpc.toml</b>{" "}
          next to the binary:
          <div className="mt-1 flex items-start gap-2">
            <textarea
              id={`${instanceId}-frpc`}
              aria-label="connector configuration"
              readOnly
              rows={Math.min(14, connector.frpcToml.split("\n").length + 1)}
              className="w-full resize-y rounded-[var(--radius)] border border-border bg-elev px-2 py-1.5 font-mono text-[11px] text-text"
              value={connector.frpcToml}
            />
            <Button
              variant="ghost"
              size="sm"
              onClick={() => void copy("toml", connector.frpcToml)}
            >
              {copyLabel("toml", "Copy", "Copied")}
            </Button>
          </div>
        </li>
        <li>
          <b className="font-medium text-text">
            3. Save this as {connector.caFileName}
          </b>{" "}
          next to frpc.toml — the connector verifies the relay against it and
          will not start without it:
          <div className="mt-1 flex items-start gap-2">
            <textarea
              id={`${instanceId}-ca`}
              aria-label="relay CA certificate"
              readOnly
              rows={6}
              className="w-full resize-y rounded-[var(--radius)] border border-border bg-elev px-2 py-1.5 font-mono text-[11px] text-text"
              value={connector.caPem}
            />
            <Button
              variant="ghost"
              size="sm"
              onClick={() => void copy("ca", connector.caPem)}
            >
              {copyLabel("ca", "Copy", "Copied")}
            </Button>
          </div>
        </li>
        <li>
          <b className="font-medium text-text">4. Run it</b> while the server is
          up:
          <ul className="mt-1 grid gap-1.5">
            {Object.entries(connector.runCommands).map(([platform, command]) => (
              <li key={platform} className="grid min-w-0 grid-cols-[4rem_minmax(0,1fr)_auto] items-center gap-2 font-mono text-[10.5px]">
                <span className="text-faint">{platform}</span>
                <TerminalBlock className="text-[10.5px]">{command}</TerminalBlock>
                <button
                  type="button"
                  className="shrink-0 text-faint hover:text-text"
                  onClick={() => void copy(`cmd:${platform}`, command)}
                >
                  {copyLabel(`cmd:${platform}`, "copy", "copied")}
                </button>
              </li>
            ))}
          </ul>
        </li>
      </ol>
      <p className="text-[11px] leading-relaxed text-faint">
        The status above flips to <i>connected</i> when the connector dials in.
        Then use <i>Refresh models</i> to read the models your server offers.
        For LM Studio: enable <i>Serve on Local Network</i> is not needed — the
        connector talks to localhost — but turn off <i>Auto-Evict</i> if you
        want several models available to one run.
      </p>
    </div>
  );
}
