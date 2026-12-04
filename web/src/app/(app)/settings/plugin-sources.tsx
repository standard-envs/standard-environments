"use client";

import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import {
  fetchSources,
  fetchSourceSuggestions,
  recheckSources,
  saveSources,
  SourceRefusal,
  type SourceValues,
  type SourcesSaved,
  type SourcesView,
  type SourceSuggestion,
} from "@/data/plugin-sources-client";
import type { PluginSourceField, PluginSources } from "@/data/plugin-settings-client";
import { API_BASE_URL } from "@/lib/api-base";
import { refusedAccess } from "@/lib/query-client";
import { useIdentity } from "@/lib/identity";
import { useZeroPluginSources, type ZeroPluginSources } from "@/lib/zero-reads";
import { ZERO_PENDING } from "@/lib/zero-connection";

/** The form's text for one value: a list is comma-separated. */
function shown(field: PluginSourceField, value: unknown): string {
  if (field.kind === "list" && Array.isArray(value)) return value.join(", ");
  return typeof value === "string" ? value : "";
}

/** The draft as the API takes it: a list field typed as text becomes its parts. */
function finished(fields: readonly PluginSourceField[], values: SourceValues): SourceValues {
  const lists = fields.filter((field) => field.kind === "list" && typeof values[field.name] === "string");
  return {
    ...values,
    ...Object.fromEntries(
      lists.map((field) => [field.name, String(values[field.name]).split(",").map((part) => part.trim()).filter(Boolean)]),
    ),
  };
}

/** A source with every field present: a flag defaults on, the rest empty. */
function blank(fields: readonly PluginSourceField[], values: SourceValues = {}): SourceValues {
  return Object.fromEntries(
    fields.map((field) => [field.name, values[field.name] ?? (field.kind === "flag" ? true : field.kind === "list" ? [] : "")]),
  );
}

/** Mount editor state only for the current viewer's authorized source snapshot. */
export function PluginSourcesSection({ plugin, spec }: { plugin: string; spec: PluginSources }) {
  const { identity, capabilities } = useIdentity();
  const snapshot = useZeroPluginSources(plugin, capabilities.isAdmin);
  if (!capabilities.isAdmin) return null;
  const scope = JSON.stringify([identity.userId, identity.role, plugin]);
  if (snapshot === undefined) return <RestSources key={scope} plugin={plugin} spec={spec} scope={scope} />;
  if (snapshot === ZERO_PENDING || !("view" in snapshot)) {
    const pending = snapshot === ZERO_PENDING;
    const message = pending ? "Reading the sources…" : "Access to the saved sources was withdrawn.";
    return (
      <section aria-label={spec.title} className="space-y-2 border-t border-border pt-3">
        <div className="flex flex-wrap items-center gap-3">
          <h3 className="font-mono text-[10.5px] text-faint">{spec.title.toLowerCase()}</h3>
          <Button type="button" variant="ghost" disabled>Add a source</Button>
          <Button type="button" variant="ghost" disabled>Find senders</Button>
          <Button type="button" variant="ghost" disabled>Recheck</Button>
        </div>
        <p role={pending ? "status" : "alert"} className="text-[12px] text-muted">{message}</p>
      </section>
    );
  }
  return <SourcesEditor key={scope} plugin={plugin} spec={spec} snapshot={snapshot} />;
}

/** Read the retained saved list once for this viewer while Zero cannot answer. */
function RestSources({ plugin, spec, scope }: { plugin: string; spec: PluginSources; scope: string }) {
  const client = useQueryClient();
  const queryKey = ["settings", "plugin-sources", scope] as const;
  const [denied, setDenied] = useState<Error>();
  const rest = useQuery({
    queryKey,
    queryFn: /** The endpoint checks this viewer's admin access. */ ({ signal }) => fetchSources(plugin, signal),
    enabled: !denied,
    retry: false,
    staleTime: Infinity,
    refetchOnMount: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchInterval: false,
  });
  useEffect(/** Forget private answers and cancel the scoped read when this fallback leaves. */ () => {
    return () => client.removeQueries({ queryKey: ["settings", "plugin-sources", scope], exact: true });
  }, [client, scope]);
  /** A refused editor cannot leave its earlier REST answer in the query cache. */
  const refuse = (failure: Error) => {
    setDenied(failure);
    client.removeQueries({ queryKey, exact: true });
  };
  if (denied || rest.error) return <p role="alert" className="text-[12px] text-err">{(denied ?? rest.error)?.message}</p>;
  if (!rest.data) return <p role="status" className="text-[12px] text-muted">Reading the sources…</p>;
  return <SourcesEditor plugin={plugin} spec={spec} snapshot={{ plugin, revision: 0, view: rest.data }}
    onCommitted={/** Use the committed body without reading the saved list again. */ (saved) => client.setQueryData<SourcesView>(queryKey, saved)}
    onRefused={refuse} />;
}

/** Edit one list, using committed REST answers or waiting for their live replica revision. */
function SourcesEditor({ plugin, spec, snapshot, onCommitted, onRefused }: {
  plugin: string; spec: PluginSources; snapshot: ZeroPluginSources;
  onCommitted?: (saved: SourcesSaved) => void; onRefused?: (failure: Error) => void;
}) {
  const scope = useRef<AbortController>(undefined);
  useEffect(/** Stop outstanding requests when the viewer or authorized list leaves. */ () => {
    const controller = new AbortController();
    scope.current = controller;
    return () => controller.abort();
  }, []);
  const [draft, setDraft] = useState<{ index: number | null; values: SourceValues; original?: string } | null>(null);
  const [suggestions, setSuggestions] = useState<SourceSuggestion[]>();
  const [finding, setFinding] = useState(false);
  const [saving, setSaving] = useState(false);
  const [rechecking, setRechecking] = useState(false);
  const [waitingRevision, setWaitingRevision] = useState<number>();
  const [error, setError] = useState<Error>();
  const [suggestionError, setSuggestionError] = useState<Error>();
  const [denied, setDenied] = useState(false);
  const loaded = snapshot.view !== null;
  const view = snapshot.view ?? { rows: [], needs_sign_in: false, sign_in: false };
  const rows = view.rows.map((row) => row.values);
  const observing = saving || rechecking || (waitingRevision !== undefined && snapshot.revision < waitingRevision);
  const busy = !loaded || observing;
  const savedKeys = new Set(rows.map((row) => String(row[spec.key])));
  const offered = suggestions?.filter((item) => !savedKeys.has(String(item.values[spec.key])));
  const refusal = error instanceof SourceRefusal ? error : null;
  if (draft?.index !== null && draft?.index !== undefined && draft.original !== JSON.stringify(rows[draft.index])) setDraft(null);

  /** A 403 withdraws every private answer and stops late requests from restoring it. */
  const failed = (cause: unknown, controller: AbortController, suggestion = false) => {
    if (controller.signal.aborted) return;
    const failure = cause instanceof Error ? cause : new Error(String(cause));
    if (refusedAccess(cause)) {
      controller.abort();
      setDraft(null);
      setSuggestions(undefined);
      setDenied(true);
      onRefused?.(failure);
    }
    if (suggestion) setSuggestionError(failure);
    else setError(failure);
  };
  /** Find senders only for this explicit click and this still-authorized editor. */
  const find = async () => {
    const controller = scope.current;
    if (!controller || !loaded || finding || controller.signal.aborted) return;
    setFinding(true);
    setSuggestionError(undefined);
    try {
      const found = await fetchSourceSuggestions(plugin, controller.signal);
      if (!controller.signal.aborted) setSuggestions(found);
    } catch (cause) { failed(cause, controller, true); }
    finally { if (!controller.signal.aborted) setFinding(false); }
  };
  /** Save the list with the draft put in place, or with one row removed. */
  const commit = async (index: number | null, values: SourceValues | null) => {
    const controller = scope.current;
    if (!controller || busy || controller.signal.aborted) return;
    const next = rows.filter((_, at) => at !== index || values !== null).map((row, at) => (at === index && values ? values : row));
    setSaving(true);
    setError(undefined);
    try {
      const saved = await saveSources(plugin, index === null && values ? [...next, values] : next, controller.signal);
      if (!controller.signal.aborted) {
        if (onCommitted) onCommitted(saved);
        else setWaitingRevision(saved.revision);
        setDraft(null);
      }
    } catch (cause) { failed(cause, controller); }
    finally { if (!controller.signal.aborted) setSaving(false); }
  };
  /** Observe current provider checks once and apply the committed answer in the active reader. */
  const recheck = async () => {
    const controller = scope.current;
    if (!controller || observing || controller.signal.aborted) return;
    setRechecking(true);
    setError(undefined);
    try {
      const checked = await recheckSources(plugin, controller.signal);
      if (!controller.signal.aborted) {
        if (onCommitted) onCommitted(checked);
        else setWaitingRevision(checked.revision);
      }
    } catch (cause) { failed(cause, controller); }
    finally { if (!controller.signal.aborted) setRechecking(false); }
  };
  if (denied) return <p role="alert" className="text-[12px] text-err">{(error ?? suggestionError)?.message}</p>;

  return (
    <section aria-label={spec.title} className="space-y-2 border-t border-border pt-3">
      <div className="flex flex-wrap items-center gap-3">
        <h3 className="font-mono text-[10.5px] text-faint">{spec.title.toLowerCase()}</h3>
        <Button type="button" variant="ghost" disabled={busy} onClick={() => setDraft({ index: null, values: blank(spec.fields) })}>
          Add a source
        </Button>
        <Button type="button" variant="ghost" disabled={!loaded || finding} onClick={() => void find()}>
          {finding ? "Reading recent mail…" : "Find senders"}
        </Button>
        <Button type="button" variant="ghost" disabled={observing} onClick={() => void recheck()}>Recheck</Button>
      </div>
      {view.needs_sign_in ? (
        <p role="status" className="font-mono text-[11px] text-warn">
          Saving needs a permission the stored sign-in does not grant.{" "}
          {view.sign_in ? (
            <a className="underline" href={`${API_BASE_URL}/plugin-events/${encodeURIComponent(plugin)}/sign-in`}>
              Sign in again
            </a>
          ) : null}
        </p>
      ) : null}
      <ul className="flex flex-col gap-1">
        {view.rows.map((row, index) => (
          <li key={String(row.values[spec.key])} className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded border border-border px-2 py-1 text-[12px]">
            <span className="font-mono">{String(row.values[spec.key])}</span>
            {row.checks.map((check) => (
              <span key={check.name} title={check.detail} className={`font-mono text-[11px] ${check.ok ? "text-faint" : "text-warn"}`}>
                {check.ok ? "✓" : "✗"} {check.name}
                {check.detail && !check.ok ? `: ${check.detail}` : ""}
              </span>
            ))}
            <span className="ml-auto flex gap-2">
              <Button type="button" variant="ghost" disabled={busy} onClick={() => setDraft({ index, values: blank(spec.fields, row.values), original: JSON.stringify(row.values) })}>
                Edit
              </Button>
              <Button type="button" variant="ghost" disabled={busy} onClick={() => commit(index, null)}>
                Remove
              </Button>
            </span>
          </li>
        ))}
      </ul>
      {suggestionError ? <p role="alert" className="text-[12px] text-err">Could not read recent mail: {suggestionError.message}</p> : null}
      {offered?.length === 0 ? <p className="text-[12px] text-muted">No new senders in recent mail.</p> : null}
      {offered?.length ? (
        <ul aria-label="Suggested senders" className="flex flex-col gap-1">
          {offered.map((item) => (
            <li key={String(item.values[spec.key])} className="flex items-center gap-3 text-[12px]">
              <span className="font-mono">{String(item.values[spec.key])}</span>
              <span className="truncate text-muted">{item.detail}</span>
              <Button type="button" variant="ghost" className="ml-auto" disabled={busy} onClick={() => setDraft({ index: null, values: blank(spec.fields, item.values) })}>
                Add
              </Button>
            </li>
          ))}
        </ul>
      ) : null}
      {draft ? (
        <form
          aria-label={draft.index === null ? "New source" : "Edit source"}
          className="grid max-w-[560px] gap-2 rounded border border-border p-3 text-[12px]"
          onSubmit={(event) => {
            event.preventDefault();
            commit(draft.index, finished(spec.fields, draft.values));
          }}
        >
          {spec.fields.map((field) =>
            field.kind === "flag" ? (
              <label key={field.name} className="flex items-center gap-2 font-mono text-[10.5px] text-faint">
                <input
                  type="checkbox"
                  checked={draft.values[field.name] !== false}
                  onChange={(event) => setDraft({ ...draft, values: { ...draft.values, [field.name]: event.target.checked } })}
                />
                {field.label}
              </label>
            ) : (
              <label key={field.name} className="grid gap-1 font-mono text-[10.5px] text-faint">
                {field.label}
                {field.required ? " *" : ""}
                <input
                  className="input"
                  required={field.required}
                  aria-invalid={refusal?.field === field.name}
                  value={shown(field, draft.values[field.name])}
                  onChange={(event) => setDraft({ ...draft, values: { ...draft.values, [field.name]: event.target.value } })}
                />
                {field.help ? <span className="text-[11px] text-muted">{field.help}</span> : null}
              </label>
            ),
          )}
          <div className="flex flex-wrap items-center gap-3">
            <Button type="submit" variant="primary" disabled={busy}>
              {saving ? "Saving…" : "Save source"}
            </Button>
            <Button type="button" variant="ghost" onClick={() => setDraft(null)}>
              Cancel
            </Button>
          </div>
        </form>
      ) : null}
      {error ? <p role="alert" className="font-mono text-[11px] text-err">{error.message}</p> : null}
    </section>
  );
}
