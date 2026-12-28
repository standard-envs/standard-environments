"use client";

import { useInfiniteQuery, useQueries } from "@tanstack/react-query";
import { useMemo, useState, type ReactNode } from "react";

import { AgentDropdown, DropdownGroup, useDropdownList } from "@/components/agent-dropdown";
import type { AgentCatalogModel, AgentModelCatalog, CredentialKind, CredentialProvider } from "@/contracts";
import { fetchCredentialModels, fetchOpenRouterModelSearch } from "@/data/client";
import { usePickerRoster } from "@/data/hooks";
import { cliEfforts } from "@/data/loop-settings-defaults";
import { appCli, type CredentialRead, type SettingModel } from "@/data/refinement-client";
import { KIND_LABEL, providerLabel } from "@/lib/credential-catalog";
import { currentListing } from "@/lib/harness-routing";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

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
  preview?: Model[];
  complete: boolean;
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

/** Read the offered credentials together so the roster includes non-preferred sign-ins. */
function CredentialModels({ props, harness, credentials }: {
  props: PickerProps;
  harness: string;
  credentials: readonly CredentialRead[];
}) {
  const picks = useMemo(() => credentials.map(({ credential_id }) => ({ harness, credentialId: credential_id })), [credentials, harness]);
  const { rows, rowErrors } = usePickerRoster(props.userId, picks, true);
  const row = rows.get(harness);
  const [open, setOpen] = useState(false);
  const eager = new Set([props.active, ...(props.rolesToCheck ?? []).map((role) => role.active)]);
  const keys = credentials.filter((each) => each.kind === "api_key")
    .sort((a, b) => Number(eager.has(b.credential_id)) - Number(eager.has(a.credential_id)));
  const prefix = ["loop-models", props.userId];
  useLiveSubjects([liveSubject.credentials(props.userId), liveSubject.listings(props.userId), liveSubject.platformModels], prefix);
  // Effort and role warnings need their keys even with the menu closed.
  const reads = useQueries({
    queries: keys.map(({ credential_id }) => ({
      queryKey: [...prefix, credential_id],
      enabled: open || eager.has(credential_id),
      queryFn: ({ signal }: { signal: AbortSignal }) => fetchCredentialModels(credential_id, signal),
    })),
  });
  const groups = credentials.map((credential): Group => {
    const id = credential.credential_id;
    const native = row?.credentialChoices?.find((each) => each.credentialId === id)?.modelCatalog
      ?? (row?.satisfyingCredentialId === id ? row.modelCatalog : undefined);
    const route = row?.modelRoutes?.find((each) => each.credentialId === id);
    const catalog: AgentModelCatalog | undefined = native ?? route?.catalog;
    const read = reads[keys.indexOf(credential)];
    const listing = route ? currentListing(route, read?.data) : read?.data;
    const full = listing && (!listing.freshness || listing.freshness === "fresh");
    const unavailable = read?.isError || listing?.freshness === "unavailable";
    let models: Model[];
    if (unavailable) models = [];
    else if (full) models = listed(listing.items);
    else if (catalog?.freshness === "unavailable") models = [];
    else models = listed(catalog?.models ?? [], catalog?.choices);
    // The embedded page can omit valid choices. Use the account list to check matches beyond it.
    let preview: Model[] | undefined;
    if (credential.provider === "openrouter" && models.length && (!catalog || catalog.truncated)) {
      const first = new Set(listed(catalog?.models ?? [], catalog?.choices).map((item) => item.value));
      preview = models.filter((item) => first.has(item.value));
    }
    const complete = !unavailable && Boolean(full || (catalog?.freshness === "fresh" && !catalog.truncated));
    return { credential, models, preview, complete };
  });
  /** Put the active account first, then sign-ins and proxies before API keys. */
  const order = ({ credential }: Group) => {
    if (credential.credential_id === props.active) return 0;
    if (credential.kind === "api_key") return 2;
    return 1;
  };
  groups.sort((a, b) => order(a) - order(b));
  return <Picker props={props} groups={groups} onOpenChange={setOpen} failed={rowErrors.has(harness) || reads.some((read) => read.isError)} />;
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

/** Share OpenRouter pages by viewer and query, then keep each key's own matches. */
function RouterGroup({ userId, group, render }: { userId: string; group: Group; render: (model: Model) => ReactNode }) {
  const list = useDropdownList()!;
  const query = list.query.trim();
  const [expanded, setExpanded] = useState(false);
  const pages = useInfiniteQuery({
    queryKey: ["loop-models", userId, "openrouter-search", query],
    enabled: list.open && Boolean(query || expanded),
    initialPageParam: 0,
    queryFn: ({ pageParam, signal }) => fetchOpenRouterModelSearch({ q: query, offset: pageParam }, signal),
    getNextPageParam: (last) => last.offset + last.limit < last.total ? last.offset + last.limit : undefined,
  });
  let models = query ? [] : group.preview ?? [];
  if (pages.data) {
    const offered = new Map(group.models.map((model) => [model.value, model]));
    models = listed(pages.data.pages.flatMap((page) => page.items)).flatMap((item) => {
      const match = offered.get(item.value);
      if (!match) return [];
      offered.delete(item.value);
      return [match];
    });
    // An account can list models missing from the public search, including ones without public prices.
    if (!pages.hasNextPage) {
      models.push(...[...offered.values()].filter((model) => matches(model, query.toLowerCase())));
    }
  }
  let label = "Show more";
  if (pages.isFetching) label = "Searching…";
  else if (pages.isError) label = "Retry search";
  return (
    <>
      {models.map(render)}
      {!pages.data || pages.hasNextPage || pages.isError ? (
        <button
          type="button" disabled={pages.isFetching}
          className="px-1.5 py-1 text-left text-xs text-accent"
          onClick={() => {
            if (pages.hasNextPage) void pages.fetchNextPage();
            else if (pages.isError) void pages.refetch();
            else setExpanded(true);
          }}
        >
          {label}
        </button>
      ) : null}
    </>
  );
}

/** Match the model id or distinct display name. */
function matches(model: Model, query: string) {
  return !query || [model.value, model.display].some((name) => name?.toLowerCase().includes(query));
}

/** Filter the default, credential and custom rows inside the shared keyboard navigator. */
function Results({ props, groups, pick }: {
  props: PickerProps;
  groups: Group[];
  pick: (model: Model, id?: string) => void;
}) {
  const list = useDropdownList()!;
  const query = list.query.trim().toLowerCase();
  const active = groups.find((group) => group.credential.credential_id === props.active && group.models.some((model) => model.value === props.model));
  return (
    <div className="grid max-h-[50vh] min-w-0 gap-1 overflow-y-auto">
      <div role="listbox" aria-label="Model results" className="grid min-w-0 gap-1">
        {props.inherit && !query ? <Option model={{ value: props.inherit, efforts: [] }} selected={!props.model} onPick={() => pick({ value: "", efforts: [] })} /> : null}
        {groups.map((group) => {
          const id = group.credential.credential_id;
          const title = credentialLabel(group.credential) + (id === props.active ? " (active)" : "");
          /** Keep identical slugs on different keys separately selectable. */
          const render = (model: Model) => (
            <Option key={model.value} model={model} selected={id === props.active && model.value === props.model} onPick={() => pick(model, id)} />
          );
          if (!group.preview) {
            const rows = group.models.filter((model) => matches(model, query));
            return rows.length ? <DropdownGroup key={id} title={title}>{rows.map(render)}</DropdownGroup> : null;
          }
          return (
            <div key={id} role="group" aria-label={title} className="grid min-w-0 gap-0.5 [&:not(:has(button))]:hidden">
              <div aria-hidden className="px-1.5 pt-1.5 pb-0.5 font-mono text-[10px] font-semibold uppercase tracking-wide text-faint">{title}</div>
              <RouterGroup userId={props.userId} group={group} render={render} />
            </div>
          );
        })}
        <div className="min-w-0 text-muted">
          <DropdownGroup title="Built-in and custom models">
            {props.models.filter((model) => matches(model, query)).map((model) => (
              <Option key={model.value} model={model} selected={!active && props.model === model.value} onPick={() => pick(model)} />
            ))}
          </DropdownGroup>
        </div>
      </div>
      {props.onAdd ? (
        <button type="button" className="px-1.5 py-1 text-left text-xs text-accent" onClick={() => { list.close(); props.onAdd?.(); }}>
          + Add custom model…
        </button>
      ) : null}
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
      <AgentDropdown summary={summary} onOpenChange={onOpenChange} disabled={props.disabled} names={{ held: props.label ?? "Model", searched: "models" }}>
        <Results props={props} groups={groups} pick={(item, id) => {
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
