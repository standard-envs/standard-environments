"use client";

import { useQuery } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";

import { Tile, TileGrid } from "@/components/ui/tile-grid";
import { Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  evalPlannerTracesParamsSchema,
  searchEvalPlannerTraces,
} from "@/data/eval-planner-client";

interface TraceSession {
  readonly id: string;
  readonly title: string;
}

interface EvalPlannerTracesProps {
  readonly userId: string;
  readonly workflowId?: string | null;
  readonly selectedSessionId?: string | null;
  readonly onSelect: (sessionId: string | null) => void;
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

/** Read-only picker of recorded sessions for one owned workflow. */
export function EvalPlannerTraces({
  userId,
  workflowId,
  selectedSessionId,
  onSelect,
}: EvalPlannerTracesProps) {
  const [draft, setDraft] = useState("");
  const [query, setQuery] = useState("");

  const parsed = evalPlannerTracesParamsSchema.safeParse({
    workflow_id: workflowId ?? "",
    q: query || undefined,
  });

  const [kept, setKept] = useState<{ key: string; rows: readonly unknown[] }>({ key: "", rows: [] });
  const filters = parsed.success ? parsed.data : null;
  const keptKey = `${userId}\u0000${workflowId ?? ""}\u0000${query}`;
  const traces = useQuery({
    queryKey: ["eval-planner-traces", userId, workflowId ?? "", query],
    queryFn: async ({ signal }) => {
      if (!filters) throw new Error("trace search is disabled without a workflow");
      const page = await searchEvalPlannerTraces(filters, { signal });
      setKept({ key: keptKey, rows: page.sessions });
      return page;
    },
    enabled: filters !== null,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });

  const keptRows = kept.key === keptKey ? kept.rows : [];
  const rows = traces.data ? traces.data.sessions : keptRows;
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
        <button type="submit" className="button-primary">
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
      {parsed.success ? null : <p className="text-sm">Choose a workflow to see its recorded sessions.</p>}
      {parsed.success && traces.isSuccess && sessions.length === 0 ? (
        <p className="text-sm">No recorded sessions.</p>
      ) : null}
      <TileGrid>
        {sessions.map((session, index) => (
          <Tile key={`${session.id}\u0000${index}`}>
            <button
              type="button"
              aria-pressed={session.id === selectedSessionId}
              onClick={() => onSelect(session.id)}
              className="text-left"
            >
              {session.title}
            </button>
          </Tile>
        ))}
      </TileGrid>
      {selectedSessionId ? (
        <button type="button" className="button-secondary" onClick={() => onSelect(null)}>
          Clear selection
        </button>
      ) : null}
    </section>
  );
}
