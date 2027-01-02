"use client";

import { skipToken, useQuery } from "@tanstack/react-query";
import { History } from "lucide-react";
import { type FormEvent, type ReactNode, useState } from "react";

import { Button } from "@/components/ui/button";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import { Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  evalPlannerTracesParamsSchema,
  searchEvalPlannerTraces,
} from "@/data/eval-planner-client";
import { fetchTraceFolders, traceKeys } from "@/data/traces-client";
import { accessFailure } from "@/lib/benchmark-query";

export interface TraceSession {
  readonly id: string;
  readonly title: string;
}

interface EvalPlannerTracesProps {
  readonly userId: string;
  readonly workflowId?: string | null;
  readonly selectedSessionId?: string | null;
  readonly onSelect: (sessionId: string | null) => void;
  /** Controls for one session, drawn only while its last read succeeded. */
  readonly sessionAction?: (session: TraceSession) => ReactNode;
}

/** A displayable session, or null when the row carries no string id. */
export function parseSession(row: unknown): TraceSession | null {
  if (!row || typeof row !== "object" || Array.isArray(row)) return null;
  const raw = row as Record<string, unknown>;
  if (!Object.hasOwn(raw, "id") || typeof raw.id !== "string" || !raw.id.trim()) return null;
  const titled = Object.hasOwn(raw, "title") && typeof raw.title === "string" ? raw.title.trim() : "";
  const title = titled || raw.id;
  return { id: raw.id, title };
}

/** The unavailable copy on 503, otherwise the fallback. */
function errorText(error: unknown, fallback: string): string {
  return error instanceof DatasetRequestError && error.status === 503 ? UNAVAILABLE : fallback;
}

/** Query recorded sessions for one validated workflow, keeping the shared cache key. */
export function useTraceSessions(
  userId: string,
  workflowId: string | null | undefined,
  query: string,
) {
  const workflowKey = workflowId ?? "";
  const parsed = evalPlannerTracesParamsSchema.safeParse({
    workflow_id: workflowKey,
    q: query || undefined,
  });
  const filters = parsed.success ? parsed.data : null;
  const traces = useQuery({
    queryKey: ["eval-planner-traces", userId, workflowKey, query],
    queryFn: filters
      ? /** Fetch recorded sessions for the validated workflow. */ ({ signal }) =>
          searchEvalPlannerTraces(filters, { signal })
      : skipToken,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const rows = traces.data?.sessions ?? [];
  const sessions = rows.flatMap((row) => {
    const session = parseSession(row);
    return session ? [session] : [];
  });
  return { traces, sessions, validWorkflow: parsed.success, hasFilters: filters !== null };
}

/** Inline workflow and recorded session selector for scope configuration. */
export function InlineTracePicker({ userId, workflowId, sessionId, savedTitle, disabled, onChange }: {
  readonly userId: string; readonly workflowId: string; readonly sessionId: string;
  readonly savedTitle?: string; readonly disabled?: boolean;
  readonly onChange: (next: { workflowId: string; sessionId: string }) => void;
}) {
  const folders = useQuery({
    queryKey: traceKeys.folders(userId), queryFn: ({ signal }) => fetchTraceFolders(signal),
    retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false,
  });
  const owned = accessFailure(folders.error) ? [] : (folders.data ?? []).filter((f) => f.owner_id === userId);
  const activeWorkflowId = owned.some((f) => f.folder_id === workflowId)
    ? workflowId
    : owned.length === 1 ? owned[0]!.folder_id : "";
  const { traces, sessions } = useTraceSessions(userId, activeWorkflowId, "");
  const hasError = folders.isError || traces.isError;
  const placeholder = hasError ? "Recorded sessions unavailable (use goal text above or retry)"
    : sessions.length > 0 ? "Optional: pull tool/command cues from a recorded Trace to Skill session..."
      : "No recorded sessions in this workspace (use goal text above)";
  const missingSelected = sessionId !== "" && !sessions.some((s) => s.id === sessionId);
  return (
    <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
      <History size={14} className="shrink-0 text-muted" aria-hidden="true" />
      {owned.length > 0 && (
        <select aria-label="Workflow for recorded session" className="input w-full min-w-0 max-w-full text-[13px] sm:w-auto sm:max-w-[200px]"
          disabled={disabled} value={activeWorkflowId} onChange={(e) => onChange({ workflowId: e.target.value, sessionId: "" })}>
          {owned.length > 1 && <option value="">Choose a workflow…</option>}
          {owned.map((f) => <option key={f.folder_id} value={f.folder_id}>{f.name}</option>)}
        </select>
      )}
      <select aria-label="Pick a recorded session" className="input w-full min-w-0 max-w-full flex-1 text-[13px] sm:max-w-[420px]"
        disabled={disabled} value={sessionId} onChange={(e) => onChange({ workflowId: activeWorkflowId, sessionId: e.target.value })}>
        <option value="">{placeholder}</option>
        {missingSelected && <option value={sessionId}>{savedTitle || sessionId.slice(0, 12)}</option>}
        {sessions.map((s) => <option key={s.id} value={s.id}>{s.title} · {s.id.slice(0, 12)}</option>)}
      </select>
      {hasError && (
        <Button type="button" variant="default" size="sm" disabled={disabled} onClick={() => {
          if (folders.isError) void folders.refetch();
          if (activeWorkflowId) void traces.refetch();
        }}>Retry traces</Button>
      )}
    </div>
  );
}

/** Pick a recorded session of one owned workflow, with the caller's controls when given. */
export function EvalPlannerTraces({
  userId,
  workflowId,
  selectedSessionId,
  onSelect,
  sessionAction,
}: EvalPlannerTracesProps) {
  const workflowKey = workflowId ?? "";
  const [prevWorkflowKey, setPrevWorkflowKey] = useState(workflowKey);
  const [draft, setDraft] = useState("");
  const [query, setQuery] = useState("");
  if (prevWorkflowKey !== workflowKey) {
    setPrevWorkflowKey(workflowKey);
    setDraft("");
    setQuery("");
  }

  const { traces, sessions, validWorkflow, hasFilters } = useTraceSessions(userId, workflowKey, query);

  /** Commit the typed text as the search. */
  const submit = (event: FormEvent) => {
    event.preventDefault();
    setQuery(draft.trim());
  };

  /** Drop the typed text and the committed search. */
  const clear = () => {
    setDraft("");
    setQuery("");
  };

  let alert = null;
  if (traces.isError && !traces.isFetching) {
    const fallback = traces.data ? "Could not refresh recorded sessions." : "Could not load recorded sessions.";
    alert = <Failure text={errorText(traces.error, fallback)} onRetry={() => void traces.refetch()} />;
  }

  return (
    <section aria-label="Recorded sessions">
      <form onSubmit={submit} className="flex flex-wrap items-center gap-2">
        <input
          aria-label="Search recorded sessions"
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          className="input w-full min-w-0 text-[12px]"
        />
        <button type="submit" className={sessionAction ? "button-secondary" : "button-primary"}>
          Search
        </button>
        <button type="button" className="button-secondary" onClick={clear}>
          Clear
        </button>
        {hasFilters ? (
          <button type="button" className="button-secondary" onClick={() => void traces.refetch()}>
            Refresh
          </button>
        ) : null}
      </form>
      {alert}
      {validWorkflow ? null : <p className="text-sm text-faint">Choose a workflow to see its recorded sessions.</p>}
      {traces.isPending && traces.fetchStatus !== "idle" ? (
        <p role="status" className="font-mono text-[11px] text-faint">Loading recorded sessions…</p>
      ) : null}
      {validWorkflow && traces.isSuccess && sessions.length === 0 ? (
        <p className="text-sm text-faint">No recorded sessions.</p>
      ) : null}
      <TileGrid>
        {sessions.map((session, index) => {
          const selected = session.id === selectedSessionId;
          return (
            <Tile key={`${session.id}\u0000${index}`} className="items-start gap-2 p-4">
              <button
                type="button"
                aria-pressed={selected}
                onClick={() => onSelect(session.id)}
                className={selected ? "text-left font-medium text-accent" : "text-left text-text"}
              >
                {session.title}
              </button>
              {traces.isError ? null : sessionAction?.(session)}
            </Tile>
          );
        })}
      </TileGrid>
      {selectedSessionId ? (
        <button type="button" className="button-secondary" onClick={() => onSelect(null)}>
          Clear selection
        </button>
      ) : null}
    </section>
  );
}
