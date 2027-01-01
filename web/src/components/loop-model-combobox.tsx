"use client";

import { useQueries, useQueryClient } from "@tanstack/react-query";
import { useCallback, useMemo, useState, type ReactNode } from "react";

import { AgentDropdown, DropdownGroup, useDropdownList } from "@/components/agent-dropdown";
import type { AgentCatalogModel, AgentModelCatalog, CredentialKind, CredentialProvider } from "@/contracts";
import { fetchCredentialModels } from "@/data/client";
import { useWorkflowPickerRow } from "@/data/hooks";
import { cliEfforts } from "@/data/loop-settings-defaults";
import { appCli, type CredentialRead, type SettingModel } from "@/data/refinement-client";
import { accessFailure } from "@/lib/benchmark-query";
import { KIND_LABEL, providerLabel } from "@/lib/credential-catalog";
import { currentListing } from "@/lib/harness-routing";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { isKeyAccessRefused, useZeroRevocationReset } from "@/lib/zero-revocation-gate";

/** Keep the owner's label and distinguish the provider and credential type. */
export function credentialLabel(credential: CredentialRead) {
  const { label, provider, kind } = credential;
  const source = provider && providerLabel(provider as CredentialProvider);
  return [label, [source && !label.toLowerCase().includes(source.toLowerCase()) ? source : "", KIND_LABEL[kind as CredentialKind] ?? kind]
    .filter(Boolean).join(" ")].join(" · ");
}

interface Model {
  value: string;
  efforts: readonly string[];
  display?: string;
}

interface Group {
  credential: CredentialRead;
  models: Model[];
  complete: boolean;
  pending: boolean;
}

/** Add a short credential id suffix when two offered credentials share the same label. */
function credentialLabels(groups: readonly Group[]) {
  const counts = new Map<string, number>();
  for (const group of groups) {
    const label = credentialLabel(group.credential);
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  return new Map(groups.map((group) => {
    const label = credentialLabel(group.credential);
    const id = group.credential.credential_id;
    return [id, (counts.get(label) ?? 0) > 1 ? `${label} · ${id.slice(0, 8)}` : label] as const;
  }));
}

interface PickerProps {
  userId: string;
  cli: string;
  models: readonly SettingModel[];
  credentials?: readonly CredentialRead[];
  active?: string | null;
  model: string | null;
  effectiveModel?: string;
  label?: string;
  inherit?: string;
  disabled?: boolean;
  effort: string;
  effortLabel?: string;
  defaultEffort?: string;
  onModel: (value: string, efforts: readonly string[], credentialId?: string) => void;
  onEffort: (value: string) => void;
  onAdd?: () => void;
  split?: boolean;
  rolesToCheck?: readonly { label: string; active?: string | null }[];
  settingsLink?: ReactNode;
  children: (model: ReactNode, effort: ReactNode) => ReactNode;
}

/** Prefer the model's own levels, including whole Antigravity slugs with no separate effort. */
function levels(props: PickerProps, model: Model) {
  if (model.efforts.length || props.cli === "agy") return model.efforts;
  const known = props.models.find((entry) => entry.value === model.value);
  return known?.efforts ?? [...cliEfforts(props.cli, props.models)];
}

/** Keep each available CLI id once, even if a gateway page repeats an embedded row. */
function listed(items: readonly AgentCatalogModel[], choices: readonly string[] = []) {
  const rows = new Map<string, Model>();
  for (const item of items) {
    if (!item.available) continue;
    rows.set(item.providerModelId, { value: item.providerModelId, display: item.displayName, efforts: item.efforts });
  }
  for (const value of choices) if (!rows.has(value)) rows.set(value, { value, efforts: [] });
  return [...rows.values()];
}

/** Read native sign-ins from the workflow card and fetch key details as needed. */
function CredentialModels({ props, harness, credentials }: {
  props: PickerProps;
  harness: string;
  credentials: readonly CredentialRead[];
}) {
  const credentialIds = useMemo(() => [...new Set(credentials.flatMap(({ kind, credential_id }) =>
    kind === "oauth_subscription" ? [credential_id] : []))].sort(), [credentials]);
  const { row, pending: rosterPending, failed, withdrawnAt } = useWorkflowPickerRow(props.userId, harness, credentialIds);
  const [open, setOpen] = useState(false);
  const eager = new Set([props.active, ...(props.rolesToCheck ?? []).map((role) => role.active)]);
  const keys = credentials.filter((each) => each.kind === "api_key" || each.kind === "api_proxy")
    .sort((a, b) => Number(eager.has(b.credential_id)) - Number(eager.has(a.credential_id)));
  const client = useQueryClient();
  const prefix = ["loop-models", props.userId];
  const resetting = useZeroRevocationReset(prefix, withdrawnAt, {
    scopeKey: prefix,
    match: (key) => key[0] === prefix[0] && key[1] === prefix[1],
  });
  /** Proxy lists are filtered to the harness. Vendor lists share one key. */
  const detailKey = ({ credential_id, kind }: CredentialRead) =>
    kind === "api_proxy" ? [...prefix, credential_id, harness] : [...prefix, credential_id];
  useLiveSubjects([liveSubject.credentials(props.userId), liveSubject.listings(props.userId), liveSubject.platformModels], prefix);
  // Effort and role warnings need their keys even with the menu closed.
  const reads = useQueries({
    queries: keys.map((key) => ({
      queryKey: detailKey(key),
      enabled: !resetting && (open || eager.has(key.credential_id)),
      queryFn: ({ signal }: { signal: AbortSignal }) => key.kind === "api_proxy"
        ? fetchCredentialModels(key.credential_id, signal, harness)
        : fetchCredentialModels(key.credential_id, signal),
    })),
  });
  const groups = credentials.map((credential): Group => {
    const id = credential.credential_id;
    const native = row?.credentialChoices?.find((each) => each.credentialId === id)?.modelCatalog
      ?? (row?.satisfyingCredentialId === id ? row.modelCatalog : undefined);
    const route = row?.modelRoutes?.find((each) => each.credentialId === id);
    const catalog: AgentModelCatalog | undefined = native ?? route?.catalog;
    const read = reads[keys.indexOf(credential)];
    const detail = resetting ? undefined : read?.data;
    const listing = route ? currentListing(route, detail) : detail;
    const full = listing && (!listing.freshness || listing.freshness === "fresh");
    // Keep the last full account list through an outage. An access refusal hides it until a successful read.
    const refused = read && (accessFailure(read.error) || isKeyAccessRefused(client, detailKey(credential)));
    const unavailable = refused || (read?.isError && !full) || listing?.freshness === "unavailable";
    let models: Model[];
    if (unavailable) models = [];
    // Refinement admits the provider ID directly (admit_roles uses by_id), including bare OpenRouter IDs.
    else if (full) models = listed(listing.items);
    else if (catalog?.freshness === "unavailable") models = [];
    else models = listed(catalog?.models ?? [], catalog?.choices);
    const complete = !unavailable && Boolean(full || (catalog?.freshness === "fresh" && !catalog.truncated));
    const pending = !unavailable && (Boolean(read && (resetting || (read.isFetching && !detail))) || (rosterPending && !full));
    return { credential, models, complete, pending };
  });
  /** Put the active account first, then sign-ins and proxies before API keys. */
  const order = ({ credential }: Group) => {
    if (credential.credential_id === props.active) return 0;
    if (credential.kind === "api_key") return 2;
    return 1;
  };
  groups.sort((a, b) => order(a) - order(b));
  return <Picker props={props} groups={groups} onOpenChange={setOpen} failed={failed || reads.some((read) => read.isError)} />;
}

/** One selectable model, with its credential supplied by the group. */
function Option({ model, selected, onPick }: { model: Model; selected: boolean; onPick: () => void }) {
  const list = useDropdownList();
  const display = model.display?.trim();
  const detail = display?.toLowerCase() === model.value.toLowerCase() ? undefined : display;
  return (
    <button
      type="button" role="option" tabIndex={-1} aria-selected={selected} title={model.value}
      aria-label={detail ? `${model.value} ${detail}` : model.value}
      className="flex min-w-0 items-center gap-2 rounded-sm px-1.5 py-1 text-left font-mono text-[11px] hover:bg-elev aria-selected:bg-accent-dim aria-selected:text-accent"
      onClick={() => { onPick(); list?.close(); }}
    >
      <span className="truncate">{model.value}</span>
      {detail ? <span className="min-w-0 truncate text-faint">{detail}</span> : null}
      {selected ? <span aria-hidden className="ml-auto">✓</span> : null}
    </button>
  );
}

/** Match the model id, display name, or its credential's label and provider. */
function matches(model: Model, query: string, credential?: CredentialRead) {
  if (!query) return true;
  const names = [model.value, model.display];
  if (credential) {
    names.push(credential.label);
    if (credential.provider) names.push(providerLabel(credential.provider as CredentialProvider));
  }
  return names.some((name) => name?.toLowerCase().includes(query));
}

const STATUS_TEXT = {
  loading: "Loading models…",
  "no-match": "No models match.",
  empty: "No models available.",
} as const;

/** Derive the filter, rows and empty status from the same credential scope. */
function modelView(
  props: Pick<PickerProps, "active" | "inherit" | "model" | "models">,
  groups: readonly Group[],
  pinned: string | null,
  search: string,
) {
  const query = search.trim().toLowerCase();
  const activeGroup = groups.find((group) => group.credential.credential_id === props.active);
  const pinnedMissing = pinned && pinned !== "all" && !groups.some((group) => group.credential.credential_id === pinned)
    ? pinned : null;
  const defaultGroup = !query && activeGroup && (activeGroup.models.length || activeGroup.pending) ? activeGroup : undefined;
  const scope = pinned ?? defaultGroup?.credential.credential_id ?? "all";
  const scopeGroups = groups.filter((group) => scope === "all" || group.credential.credential_id === scope);
  const scopePending = scopeGroups.some((group) => group.pending);
  const credentialGroups = scopeGroups.map(({ credential, models }) => ({
    credential, rows: query ? models.filter((model) => matches(model, query, credential)) : models,
  })).filter(({ rows }) => rows.length);
  const catalogModels = props.models.filter((model) => matches(model, query));
  const inherit = query ? undefined : props.inherit;
  const hasRows = Boolean(credentialGroups.length || catalogModels.length || inherit);
  const activeHasModel = activeGroup?.models.some((model) => model.value === props.model);
  let status: keyof typeof STATUS_TEXT | null = null;
  if (!hasRows) {
    if (scopePending) status = "loading";
    else if (query) status = "no-match";
    else status = "empty";
  }
  return {
    scope, pinnedMissing, showFilter: groups.length > 1 || pinnedMissing !== null,
    credentialGroups, catalogModels, inherit, activeHasModel, status,
  };
}

/** Filter the default, credential and custom rows inside the shared keyboard navigator. */
function Results({ props, groups, pick, pinned, onPin }: {
  props: PickerProps;
  groups: Group[];
  pick: (model: Model, id?: string) => void;
  pinned: string | null;
  onPin: (scope: string) => void;
}) {
  const list = useDropdownList()!;
  const view = modelView(props, groups, pinned, list.query);
  const labels = credentialLabels(groups);
  return (
    <div className="grid min-w-0 gap-1">
      {view.showFilter ? (
        <select
          aria-label="Credential filter" className="h-7 min-w-0 w-full rounded-sm border border-field-border bg-bg px-1.5 font-mono text-[11px] text-muted"
          value={view.scope} onChange={(event) => onPin(event.target.value)}
        >
          {groups.map((group) => {
            const id = group.credential.credential_id;
            return <option key={id} value={id}>{labels.get(id) ?? credentialLabel(group.credential)}{id === props.active ? " (active)" : ""}</option>;
          })}
          {view.pinnedMissing ? <option value={view.pinnedMissing} disabled>Credential no longer offered</option> : null}
          <option value="all">All credentials</option>
        </select>
      ) : null}
      <div className="grid max-h-[50vh] min-w-0 gap-1 overflow-y-auto">
        <div role="listbox" aria-label="Model results" className="grid min-w-0 gap-1">
          {view.inherit ? <Option model={{ value: view.inherit, efforts: [] }} selected={!props.model} onPick={() => pick({ value: "", efforts: [] })} /> : null}
          {view.credentialGroups.map(({ credential, rows }) => {
            const id = credential.credential_id;
            const title = (labels.get(id) ?? credentialLabel(credential)) + (id === props.active ? " (active)" : "");
            /** Keep identical slugs on different keys separately selectable. */
            const render = (model: Model) => (
              <Option key={model.value} model={model} selected={id === props.active && model.value === props.model} onPick={() => pick(model, id)} />
            );
            return <DropdownGroup key={id} title={title}>{rows.map(render)}</DropdownGroup>;
          })}
          <div className="min-w-0 text-muted">
            <DropdownGroup title="Built-in and custom models">
              {view.catalogModels.map((model) => (
                <Option key={model.value} model={model} selected={!view.activeHasModel && props.model === model.value} onPick={() => pick(model)} />
              ))}
            </DropdownGroup>
          </div>
        </div>
        {view.status ? (
          <div role="status" className={`px-1.5 py-1 text-xs ${view.status === "loading" ? "text-accent" : "text-warn"}`}>
            {STATUS_TEXT[view.status]}
          </div>
        ) : null}
        {props.onAdd ? (
          <button type="button" className="px-1.5 py-1 text-left text-xs text-accent" onClick={() => { list.close(); props.onAdd?.(); }}>
            + Add custom model…
          </button>
        ) : null}
      </div>
    </div>
  );
}

/** Resolve effort from the selected credential before falling back to the service list. */
function Picker({ props, groups, failed, onOpenChange }: {
  props: PickerProps;
  groups: Group[];
  failed?: boolean;
  onOpenChange?: (open: boolean) => void;
}) {
  const [picked, setPicked] = useState<{ model: Model; id: string; cli: string }>();
  const [pinned, setPinned] = useState<string | null>(null);
  /** Keep the dropdown from refocusing search on every picker render. */
  const onOpenChangeStable = useCallback((open: boolean) => {
    if (!open) setPinned(null);
    onOpenChange?.(open);
  }, [onOpenChange]);
  const value = props.effectiveModel ?? props.model;
  const applies = picked && (props.split ? props.rolesToCheck?.some((role) => role.active === picked.id) : picked.id === props.active);
  const recent = applies && picked.model.value === value && picked.cli === props.cli
    && groups.some((group) => group.credential.credential_id === picked.id) ? picked : undefined;
  const active = groups.find((each) => each.credential.credential_id === (recent?.id ?? props.active));
  const selected = active?.models.find((each) => each.value === value) ?? recent?.model ?? props.models.find((each) => each.value === value);
  let efforts: readonly string[] = [];
  if (selected) efforts = levels(props, selected);
  else if (value) efforts = [...cliEfforts(props.cli, props.models)];
  const included = props.cli === "agy" && selected && !efforts.length;
  const summary = props.model || props.inherit || "Choose a model";
  const warnings = props.rolesToCheck?.flatMap(({ label, active }) => {
    const group = groups.find((each) => each.credential.credential_id === active);
    if (!group) return [`${label} needs a sign-in or key.`];
    if (!value || !group.complete || group.models.some((model) => model.value === value)) return [];
    return [`${label}’s credential doesn’t list ${value}.`];
  });
  const model = (
    <>
      <AgentDropdown summary={summary} onOpenChange={onOpenChangeStable} disabled={props.disabled} names={{ held: props.label ?? "Model", searched: "models" }}>
        <Results props={props} groups={groups} pinned={pinned} onPin={setPinned} pick={(item, id) => {
          setPicked(id ? { cli: props.cli, id, model: item } : undefined);
          props.onModel(item.value, levels(props, item), id);
        }} />
        {failed ? <p className="text-xs text-warn">Some model lists could not be loaded.</p> : null}
      </AgentDropdown>
      {warnings?.map((warning, index) => (
        <p key={warning} className="text-xs text-warn">{warning} {index === 0 ? props.settingsLink : null}</p>
      ))}
    </>
  );
  const effort = (
    <select
      className="input max-w-full text-[12px]" aria-label={props.effortLabel ?? "Effort"}
      value={included ? "" : props.effort} disabled={props.disabled || included || props.model === null}
      onChange={(event) => props.onEffort(event.target.value)}
    >
      {!included && props.effort && !efforts.includes(props.effort) ? <option value={props.effort}>{props.effort}</option> : null}
      <option value="">{included ? "Included in model name" : props.defaultEffort ?? ""}</option>
      {!included && efforts.map((level) => <option key={level} value={level}>{level}</option>)}
    </select>
  );
  return props.children(model, effort);
}

/** Mount credential reads only for a known CLI with an owner's offers. */
export function LoopModelCombobox(props: PickerProps) {
  // Parents wait for the initial credential read. Dropping the last offer also drops its cached selection here.
  const harness = appCli(props.cli);
  return harness && props.credentials?.length
    ? <CredentialModels props={props} harness={harness} credentials={props.credentials} />
    : <Picker props={props} groups={[]} />;
}
