"use client";

import { skipToken, useQuery } from "@tanstack/react-query";
import { type FormEvent, type ReactNode, useState } from "react";

import { Tile, TileGrid } from "@/components/ui/tile-grid";
import { Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  evalPlannerTracesParamsSchema,
  searchEvalPlannerTraces,
} from "@/data/eval-planner-client";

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
function parseSession(row: unknown): TraceSession | null {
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
        {filters !== null ? (
          <button type="button" className="button-secondary" onClick={() => void traces.refetch()}>
            Refresh
          </button>
        ) : null}
      </form>
      {alert}
      {parsed.success ? null : <p className="text-sm text-faint">Choose a workflow to see its recorded sessions.</p>}
      {traces.isPending && traces.fetchStatus !== "idle" ? (
        <p role="status" className="font-mono text-[11px] text-faint">Loading recorded sessions…</p>
      ) : null}
      {parsed.success && traces.isSuccess && sessions.length === 0 ? (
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
