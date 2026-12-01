"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  fetchSourceSuggestions,
  fetchSources,
  saveSources,
  SourceRefusal,
  type SourceValues,
  type SourcesView,
} from "@/data/plugin-sources-client";
import type { PluginSourceField, PluginSources } from "@/data/plugin-settings-client";
import { API_BASE_URL } from "@/lib/api-base";
import { refusedAccess } from "@/lib/query-client";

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

/** A triggered plugin's sources: each with its checks, an editor for one at a time, and
 *  senders found in the provider that may be added. Saving sends the whole list. */
export function PluginSourcesSection({ plugin, spec }: { plugin: string; spec: PluginSources }) {
  const queryClient = useQueryClient();
  const key = ["settings", "plugins", plugin, "sources"] as const;
  const suggestionsKey = [...key, "suggestions"] as const;
  const [draft, setDraft] = useState<{ index: number | null; values: SourceValues } | null>(null);
  // Both reads pass the same admin check, so a 403 on either closes the editor and resets the other
  // read, which came through that access; resetting the list also reads it again.
  /** Rethrow a failed read, first dropping what the section holds when it was refused with 403. */
  const dropOnRefusal = (other: readonly unknown[]) => (error: unknown): never => {
    if (refusedAccess(error)) {
      setDraft(null);
      void queryClient.resetQueries({ queryKey: other, exact: true });
    }
    throw error;
  };
  const view = useQuery({
    queryKey: key,
    queryFn: /** The saved list. */ ({ signal }) => fetchSources(plugin, signal).catch(dropOnRefusal(suggestionsKey)),
  });
  const suggestions = useQuery({
    queryKey: suggestionsKey,
    queryFn: /** Senders found in the provider. */ ({ signal }) => fetchSourceSuggestions(plugin, signal).catch(dropOnRefusal(key)),
    enabled: false,
  });
  const save = useMutation({
    mutationFn: (rows: SourceValues[]) => saveSources(plugin, rows),
    onSuccess: (saved: SourcesView) => {
      queryClient.setQueryData(key, saved);
      setDraft(null);
    },
  });
  // Every save sends the whole list, so nothing may change until the saved one has loaded,
  // and no new draft starts while a save is in flight (its success clears the draft).
  const loaded = view.data !== undefined;
  const busy = !loaded || save.isPending;
  const rows = view.data?.rows.map((row) => row.values) ?? [];
  const savedKeys = new Set(rows.map((row) => String(row[spec.key])));
  const offered = suggestions.data?.filter((item) => !savedKeys.has(String(item.values[spec.key])));
  const refusal = save.error instanceof SourceRefusal ? save.error : null;

  /** Save the list with the draft put in place, or with one row removed. */
  const commit = (index: number | null, values: SourceValues | null) => {
    if (!loaded) return;
    const next = rows.filter((_, at) => at !== index || values !== null).map((row, at) => (at === index && values ? values : row));
    save.mutate(index === null && values ? [...next, values] : next);
  };

  return (
    <section aria-label={spec.title} className="space-y-2 border-t border-border pt-3">
      <div className="flex items-center gap-3">
        <h3 className="font-mono text-[10.5px] text-faint">{spec.title.toLowerCase()}</h3>
        <Button type="button" variant="ghost" disabled={busy} onClick={() => setDraft({ index: null, values: blank(spec.fields) })}>
          Add a source
        </Button>
        <Button type="button" variant="ghost" disabled={suggestions.isFetching} onClick={() => void suggestions.refetch()}>
          {suggestions.isFetching ? "Reading recent mail…" : "Find senders"}
        </Button>
      </div>
      {view.data?.needs_sign_in ? (
        <p role="status" className="font-mono text-[11px] text-warn">
          Saving needs a permission the stored sign-in does not grant.{" "}
          {view.data.sign_in ? (
            <a className="underline" href={`${API_BASE_URL}/plugin-events/${encodeURIComponent(plugin)}/sign-in`}>
              Sign in again
            </a>
          ) : null}
        </p>
      ) : null}
      {view.isError ? <p role="alert" className="text-[12px] text-err">Could not read the sources: {view.error.message}</p> : null}
      {view.isPending ? <p className="text-[12px] text-muted">Reading the sources…</p> : null}
      <ul className="flex flex-col gap-1">
        {view.data?.rows.map((row, index) => (
          <li key={String(row.values[spec.key])} className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded border border-border px-2 py-1 text-[12px]">
            <span className="font-mono">{String(row.values[spec.key])}</span>
            {row.checks.map((check) => (
              <span key={check.name} title={check.detail} className={`font-mono text-[11px] ${check.ok ? "text-faint" : "text-warn"}`}>
                {check.ok ? "✓" : "✗"} {check.name}
                {check.detail && !check.ok ? `: ${check.detail}` : ""}
              </span>
            ))}
            <span className="ml-auto flex gap-2">
              <Button type="button" variant="ghost" disabled={busy} onClick={() => setDraft({ index, values: blank(spec.fields, row.values) })}>
                Edit
              </Button>
              <Button type="button" variant="ghost" disabled={save.isPending} onClick={() => commit(index, null)}>
                Remove
              </Button>
            </span>
          </li>
        ))}
      </ul>
      {suggestions.isError ? <p role="alert" className="text-[12px] text-err">Could not read recent mail: {suggestions.error.message}</p> : null}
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
          <div className="flex items-center gap-3">
            <Button type="submit" variant="primary" disabled={save.isPending || !loaded}>
              {save.isPending ? "Saving…" : "Save source"}
            </Button>
            <Button type="button" variant="ghost" onClick={() => setDraft(null)}>
              Cancel
            </Button>
          </div>
        </form>
      ) : null}
      {save.error ? <p role="alert" className="font-mono text-[11px] text-err">{save.error.message}</p> : null}
    </section>
  );
}
