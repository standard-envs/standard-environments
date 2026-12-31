"use client";

import { useEffect, useRef, useState } from "react";

import { DatasetRequestError } from "@/data/dataset-client";
import { readRefinementLogs, type RefinementLogSelector, type RefinementLogSnapshot } from "@/data/refinement-client";
import { formatViewerTimestamp } from "@/lib/utils";

import { Failure } from "./workflow-refinement";

/** Map a Cloud Batch state name to its semantic text tone. */
function batchStateColor(state: string): string {
  if (state === "FAILED") return "text-err";
  if (state === "SUCCEEDED") return "text-ok";
  return "text-text";
}

/** Show the service timestamp as written when the browser cannot parse it. */
function LogTime({ at }: { at: string }) {
  if (!Number.isFinite(Date.parse(at))) return <span className="tabular-nums text-faint">{at}</span>;
  return <time className="tabular-nums text-faint" dateTime={at} title={at}>{formatViewerTimestamp(at)}</time>;
}

/** Show the available parts of one snapshot in service order. */
function Snapshot({ logs: { batch, progress, activity } }: { logs: RefinementLogSnapshot }) {
  if (!batch && !progress.length && !activity.length) {
    return <p className="text-muted">No logs recorded yet.</p>;
  }
  return (
    <>
      {batch && (
        <div className="space-y-1 text-muted">
          <h3 className="font-sans text-[11px] font-semibold text-text">
            Cloud Batch · <span className={batchStateColor(batch.state)}>{batch.state}</span>
          </h3>
          {batch.created_at && <p>Created · <LogTime at={batch.created_at} /></p>}
          {Object.entries(batch.timestamps).map(([state, at]) => (
            <p key={state}><span className="text-text">{state}</span> · <LogTime at={at} /></p>
          ))}
        </div>
      )}
      {progress.length > 0 && (
        <div className="space-y-1 text-muted">
          <h3 className="font-sans text-[11px] font-semibold text-text">Progress</h3>
          {progress.map(({ phase, at, text }, index) => (
            <p key={index}>
              <span className="font-medium text-text">{phase}</span> · <LogTime at={at} /> <span>{text}</span>
            </p>
          ))}
        </div>
      )}
      {activity.length > 0 && (
        <div className="space-y-1 text-muted">
          <h3 className="font-sans text-[11px] font-semibold text-text">Redacted activity</h3>
          {activity.map(({ phase, text }, index) => (
            <p key={index}><span className="font-medium text-text">{phase}</span> · <span>{text}</span></p>
          ))}
        </div>
      )}
    </>
  );
}

/** Own the Logs disclosure state so callers can place the trigger and full-width panel separately. */
export function useRefinementLogs(
  workflowId: string,
  selector: RefinementLogSelector,
  { enabled = true, resetKey = "" }: { enabled?: boolean; resetKey?: string } = {},
) {
  const pending = useRef<{ scope: string; controller: AbortController } | null>(null);
  const scope = `${enabled ? "1" : "0"}:${resetKey}`;
  const [entry, setEntry] = useState<{
    scope: string;
    value: RefinementLogSnapshot | "loading" | "missing" | "failed";
  } | null>(null);
  const view = enabled && entry?.scope === scope ? entry.value : null;

  useEffect(() => () => {
    if (pending.current?.scope === scope) pending.current.controller.abort();
    setEntry((prev) => (prev?.scope === scope ? null : prev));
  }, [scope]);
  useEffect(() => () => { pending.current?.controller.abort(); }, []);

  /** Ignore late replies after the owner closes, reopens, or switches Logs scope. */
  async function load() {
    pending.current?.controller.abort();
    const requestScope = scope;
    const controller = new AbortController();
    pending.current = { scope: requestScope, controller };
    setEntry({ scope: requestScope, value: "loading" });
    try {
      const logs = await readRefinementLogs(workflowId, selector, controller.signal);
      if (!controller.signal.aborted && pending.current?.controller === controller) {
        setEntry((prev) => (prev && prev.scope !== requestScope ? prev : { scope: requestScope, value: logs }));
      }
    } catch (error) {
      if (controller.signal.aborted || pending.current?.controller !== controller) return;
      const next = error instanceof DatasetRequestError && error.status === 404 ? "missing" : "failed";
      setEntry((prev) => (prev && prev.scope !== requestScope ? prev : { scope: requestScope, value: next }));
    }
  }

  /** Open with a fresh read or forget the snapshot. */
  function toggle() {
    if (view === null) return void load();
    pending.current?.controller.abort();
    pending.current = null;
    setEntry(null);
  }

  if (!enabled) return { open: false, trigger: null, panel: null };

  let content = null;
  if (view === "loading") {
    content = <p role="status" className="text-muted">Loading logs…</p>;
  } else if (view === "failed") {
    content = <Failure text="Could not load logs." onRetry={load} />;
  } else if (view !== null) {
    content = view === "missing" ? <p className="text-warn">Logs not found.</p> : <Snapshot logs={view} />;
  }

  const open = view !== null;
  const trigger = (
    <button type="button" className="button-secondary h-8 whitespace-nowrap" aria-expanded={open} onClick={toggle}>
      Logs
    </button>
  );
  const panel = open ? (
    <section
      aria-label="Refinement logs"
      className="overflow-hidden rounded-[var(--radius)] border border-border bg-screen font-mono text-[11.5px] [overflow-wrap:anywhere]"
    >
      <div className="flex items-center justify-between gap-2 border-b border-border-soft bg-elev/70 px-3 py-1.5">
        <span className="font-sans text-[11px] font-medium text-muted">Refinement logs</span>
        {view !== "loading" && view !== "failed" ? (
          <button type="button" className="button-secondary h-7 min-h-7 px-2.5 text-[11px]" onClick={load}>
            Refresh
          </button>
        ) : null}
      </div>
      <div className="max-h-96 space-y-3 overflow-y-auto p-3">
        {content}
      </div>
    </section>
  ) : null;

  return { open, trigger, panel };
}

/** Keep the owner's logs local to the open disclosure, independent of live status updates. */
export function RefinementLogs({ workflowId, selector }: {
  workflowId: string;
  selector: RefinementLogSelector;
}) {
  const { trigger, panel } = useRefinementLogs(workflowId, selector);
  return (
    <div className="min-w-0 text-[11.5px]">
      {trigger}
      {panel ? <div className="mt-2">{panel}</div> : null}
    </div>
  );
}
