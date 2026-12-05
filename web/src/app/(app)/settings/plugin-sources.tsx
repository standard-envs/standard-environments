"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import { ApiRequestError } from "@/data/client";
import {
  fetchSources,
  fetchSourceSuggestions,
  recheckSources,
  saveSources,
  SourceRefusal,
  type SourceValues,
  type SourcesSaved,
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

/** Stop reading or editing when access is refused or the plugin no longer exists. */
function sourcesWithdrawn(error: unknown): boolean {
  return refusedAccess(error) || (error as { status?: unknown } | null)?.status === 404;
}

/** Mount editor state only for the current viewer's authorized source snapshot. */
export function PluginSourcesSection({ plugin, spec }: { plugin: string; spec: PluginSources }) {
  const { identity, capabilities } = useIdentity();
  const snapshot = useZeroPluginSources(plugin, capabilities.isAdmin);
  if (!capabilities.isAdmin) return null;
  const scope = JSON.stringify([identity.userId, identity.role, plugin]);
  if (snapshot !== undefined && snapshot !== ZERO_PENDING && !("view" in snapshot)) {
    return <SourcesPending spec={spec} withdrawn />;
  }
  return <AuthorizedSources key={scope} plugin={plugin} spec={spec} scope={scope} snapshot={snapshot} />;
}

/** Explain a read in progress or an explicitly withdrawn authorized view. */
function SourcesPending({ spec, withdrawn = false }: { spec: PluginSources; withdrawn?: boolean }) {
  return (
    <section aria-label={spec.title} className="space-y-2 border-t border-border pt-3">
      <div className="flex flex-wrap items-center gap-3">
        <h3 className="font-mono text-[10.5px] text-faint">{spec.title.toLowerCase()}</h3>
        <Button type="button" variant="ghost" disabled>Add a source</Button>
        <Button type="button" variant="ghost" disabled>Find senders</Button>
        <Button type="button" variant="ghost" disabled>Recheck</Button>
      </div>
      <p role={withdrawn ? "alert" : "status"} className="text-[12px] text-muted">
        {withdrawn ? "Access to the saved sources was withdrawn." : "Reading the sources…"}
      </p>
    </section>
  );
}

/** Retain committed revisions and requests across reader changes within one authorized scope. */
function AuthorizedSources({ plugin, spec, scope, snapshot }: {
  plugin: string; spec: PluginSources; scope: string;
  snapshot: ZeroPluginSources | typeof ZERO_PENDING | undefined;
}) {
  const client = useQueryClient();
  const queryKey = ["settings", "plugin-sources", scope] as const;
  const [committed, setCommitted] = useState<SourcesSaved>();
  const [denied, setDenied] = useState<Error>();
  const usingFallback = snapshot === undefined;
  const live = snapshot !== ZERO_PENDING ? snapshot : undefined;
  const [reader, setReader] = useState({ usingFallback, revisionFloor: live?.revision ?? 0 });
  // Only a commit confirmed during this fallback episode can substitute for a failed read.
  const revisionBeforeFallback = usingFallback && !reader.usingFallback ? committed?.revision : undefined;
  const revisionFloor = Math.max(reader.revisionFloor, live?.revision ?? 0, revisionBeforeFallback ?? 0);
  if (usingFallback !== reader.usingFallback || revisionFloor !== reader.revisionFloor) {
    setReader({ usingFallback, revisionFloor });
  }
  /** A refusal closes this authorized scope across every reader transition. */
  const refuse = (failure: Error) => {
    setDenied(failure);
    setCommitted(undefined);
    client.removeQueries({ queryKey, exact: true });
  };
  const rest = useQuery({
    queryKey,
    queryFn: /** A fallback read cannot supersede a write confirmed after it started. */ async ({ signal }) => {
      const revision = committed?.revision ?? 0;
      try { return { revision, view: await fetchSources(plugin, signal) }; }
      catch (cause) {
        if (!signal.aborted && sourcesWithdrawn(cause)) refuse(cause instanceof Error ? cause : new Error(String(cause)));
        throw cause;
      }
    },
    enabled: usingFallback && !denied,
    retry: false,
    staleTime: Infinity,
    refetchOnMount: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchInterval: false,
  });
  useEffect(/** Cancel fallback reads and discard private cache when the live reader takes over. */ () => {
    if (snapshot !== undefined) client.removeQueries({ queryKey: ["settings", "plugin-sources", scope], exact: true });
  }, [client, scope, snapshot]);
  useEffect(/** Forget private answers and cancel the scoped read when authorization leaves. */ () => {
    return () => client.removeQueries({ queryKey: ["settings", "plugin-sources", scope], exact: true });
  }, [client, scope]);
  if (denied) return <p role="alert" className="text-[12px] text-err">{denied.message}</p>;
  const crossingCommit = committed && committed.revision > revisionFloor ? committed : undefined;
  const fallback = rest.data && rest.data.revision >= (crossingCommit?.revision ?? 0) ? rest.data.view : crossingCommit;
  const reading = snapshot === ZERO_PENDING || (usingFallback && !rest.isFetched);
  const retrying = rest.isFetched && rest.fetchStatus !== "idle";
  const readNotice = usingFallback && (rest.error || retrying) ? (
    <div className="flex flex-wrap items-center gap-2">
      {retrying ? <p role="status" className="text-[12px] text-muted">Reading the sources…</p>
        : <p role="alert" className="text-[12px] text-err">{rest.error?.message}</p>}
      <Button type="button" disabled={retrying}
        onClick={/** Join the in-flight GET if a click arrives before the button disables. */ () => void rest.refetch({ cancelRefetch: false })}>
        Retry
      </Button>
    </div>
  ) : undefined;
  const current = live ?? { plugin, revision: committed?.revision ?? 0, view: reading ? null : fallback ?? null };
  return <SourcesEditor plugin={plugin} spec={spec} snapshot={current} reading={reading}
    readNotice={readNotice}
    committedRevision={committed?.revision} onCommitted={setCommitted} onRefused={refuse} />;
}

/** Edit one list, using committed REST answers or waiting for their live replica revision. */
function SourcesEditor({ plugin, spec, snapshot, reading, readNotice, committedRevision, onCommitted, onRefused }: {
  plugin: string; spec: PluginSources; snapshot: ZeroPluginSources;
  reading: boolean; readNotice?: ReactNode; committedRevision?: number;
  onCommitted: (saved: SourcesSaved) => void; onRefused: (failure: Error) => void;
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
  const [error, setError] = useState<Error>();
  const [saveConflict, setSaveConflict] = useState<{ original?: string; values: SourceValues | null }>();
  const [suggestionError, setSuggestionError] = useState<Error>();
  const loaded = snapshot.view !== null;
  const view = snapshot.view ?? { rows: [], needs_sign_in: false, sign_in: false };
  const rows = view.rows.map((row) => row.values);
  const observing = saving || rechecking || (committedRevision !== undefined && snapshot.revision < committedRevision);
  const busy = !loaded || observing;
  const savedKeys = new Set(rows.map((row) => String(row[spec.key])));
  const offered = suggestions?.filter((item) => !savedKeys.has(String(item.values[spec.key])));
  const refusal = error instanceof SourceRefusal ? error : null;
  if (loaded && draft?.index !== null && draft?.index !== undefined && draft.original !== JSON.stringify(rows[draft.index])) setDraft(null);

  /** An edit to the form supersedes the previous Save attempt. */
  const editDraft = (next: typeof draft) => {
    setDraft(next);
    setSaveConflict(undefined);
  };

  /** A refusal withdraws every private answer and stops late requests from restoring it. */
  const failed = (cause: unknown, controller: AbortController, suggestion = false) => {
    if (controller.signal.aborted) return;
    const failure = cause instanceof Error ? cause : new Error(String(cause));
    if (sourcesWithdrawn(cause)) {
      controller.abort();
      setDraft(null);
      setSuggestions(undefined);
      onRefused(failure);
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
    // Keep whole-list PUTs so concurrent admins retain last-commit-wins behavior.
    // This editor waits for its confirmed revision before another live PUT.
    const next = rows.filter((_, at) => at !== index || values !== null).map((row, at) => (at === index && values ? values : row));
    setSaving(true);
    setError(undefined);
    setSaveConflict(undefined);
    try {
      const saved = await saveSources(plugin, index === null && values ? [...next, values] : next, controller.signal);
      if (!controller.signal.aborted) {
        onCommitted(saved);
        setDraft(null);
      }
    } catch (cause) {
      if (!controller.signal.aborted && cause instanceof ApiRequestError && cause.status === 409) {
        setSaveConflict({ original: index === null ? undefined : JSON.stringify(rows[index]), values });
      } else {
        failed(cause, controller);
      }
    }
    finally { if (!controller.signal.aborted) setSaving(false); }
  };
  /** Retry the edit against the current list if its original row still matches. */
  const retrySave = () => {
    if (!saveConflict || busy) return;
    const index = saveConflict.original === undefined ? null : rows.findIndex((row) => JSON.stringify(row) === saveConflict.original);
    if (index === -1) {
      setSaveConflict(undefined);
      setError(new Error("The source changed. Review the current list and try again."));
      return;
    }
    void commit(index, saveConflict.values);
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
        onCommitted(checked);
      }
    } catch (cause) { failed(cause, controller); }
    finally { if (!controller.signal.aborted) setRechecking(false); }
  };
  if (!loaded && readNotice) return readNotice;
  if (reading) return <SourcesPending spec={spec} />;

  return (
    <section aria-label={spec.title} className="space-y-2 border-t border-border pt-3">
      <div className="flex flex-wrap items-center gap-3">
        <h3 className="font-mono text-[10.5px] text-faint">{spec.title.toLowerCase()}</h3>
        <Button type="button" variant="ghost" disabled={busy} onClick={() => editDraft({ index: null, values: blank(spec.fields) })}>
          Add a source
        </Button>
        <Button type="button" variant="ghost" disabled={!loaded || finding} onClick={() => void find()}>
          {finding ? "Reading recent mail…" : "Find senders"}
        </Button>
        <Button type="button" variant="ghost" disabled={observing} onClick={() => void recheck()}>Recheck</Button>
      </div>
      {readNotice}
      {!loaded ? <p role="status" className="text-[12px] text-muted">Saved source checks are unavailable.</p> : null}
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
              <Button type="button" variant="ghost" disabled={busy} onClick={() => editDraft({ index, values: blank(spec.fields, row.values), original: JSON.stringify(row.values) })}>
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
              <Button type="button" variant="ghost" className="ml-auto" disabled={busy} onClick={() => editDraft({ index: null, values: blank(spec.fields, item.values) })}>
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
                  onChange={(event) => editDraft({ ...draft, values: { ...draft.values, [field.name]: event.target.checked } })}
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
                  onChange={(event) => editDraft({ ...draft, values: { ...draft.values, [field.name]: event.target.value } })}
                />
                {field.help ? <span className="text-[11px] text-muted">{field.help}</span> : null}
              </label>
            ),
          )}
          <div className="flex flex-wrap items-center gap-3">
            <Button type="submit" variant="primary" disabled={busy}>
              {saving ? "Saving…" : "Save source"}
            </Button>
            <Button type="button" variant="ghost" onClick={() => editDraft(null)}>
              Cancel
            </Button>
          </div>
        </form>
      ) : null}
      {saveConflict ? (
        <div className="flex flex-wrap items-center gap-2">
          <p role="alert" className="text-[12px] text-warn">Another save for this plugin is in progress.</p>
          <Button type="button" aria-label="Retry save" disabled={busy} onClick={retrySave}>Retry</Button>
        </div>
      ) : null}
      {error ? <p role="alert" className="font-mono text-[11px] text-err">{error.message}</p> : null}
    </section>
  );
}
