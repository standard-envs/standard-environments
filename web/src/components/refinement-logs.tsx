"use client";

import { useEffect, useRef, useState } from "react";

import { DatasetRequestError } from "@/data/dataset-client";
import { readRefinementLogs, type RefinementLogSelector, type RefinementLogSnapshot } from "@/data/refinement-client";
import { formatViewerTimestamp } from "@/lib/utils";

import { Failure } from "./workflow-refinement";

/** Show the service timestamp as written when the browser cannot parse it. */
function LogTime({ at }: { at: string }) {
  if (!Number.isFinite(Date.parse(at))) return <span className="text-muted">{at}</span>;
  return <time className="text-muted" dateTime={at} title={at}>{formatViewerTimestamp(at)}</time>;
}

/** Show the available parts of one snapshot in service order. */
function Snapshot({ logs: { batch, progress, activity } }: { logs: RefinementLogSnapshot }) {
  if (!batch && !progress.length && !activity.length) {
    return <p className="text-muted">No logs recorded yet.</p>;
  }
  return (
    <>
      {batch && (
        <div className="space-y-1">
          <h3 className="font-medium">Cloud Batch · <span className="text-accent">{batch.state}</span></h3>
          {batch.created_at && <p>Created · <LogTime at={batch.created_at} /></p>}
          {Object.entries(batch.timestamps).map(([state, at]) => (
            <p key={state}><span>{state}</span> · <LogTime at={at} /></p>
          ))}
        </div>
      )}
      {progress.length > 0 && (
        <div className="space-y-1">
          <h3 className="font-medium">Progress</h3>
          {progress.map(({ phase, at, text }, index) => (
            <p key={index}>
              <span className="text-accent">{phase}</span> · <LogTime at={at} /> <span>{text}</span>
            </p>
          ))}
        </div>
      )}
      {activity.length > 0 && (
        <div className="space-y-1">
          <h3 className="font-medium">Redacted activity</h3>
          {activity.map(({ phase, text }, index) => (
            <p key={index}><span className="text-accent">{phase}</span> · <span>{text}</span></p>
          ))}
        </div>
      )}
    </>
  );
}

/** Keep the owner's logs local to the open disclosure, independent of live status updates. */
export function RefinementLogs({ workflowId, selector }: {
  workflowId: string;
  selector: RefinementLogSelector;
}) {
  const pending = useRef<AbortController | null>(null);
  const [view, setView] = useState<RefinementLogSnapshot | "loading" | "missing" | "failed" | null>(null);
  useEffect(() => () => pending.current?.abort(), []);

  /** Ignore late replies after the owner closes or reopens Logs. */
  async function load() {
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    setView("loading");
    try {
      const logs = await readRefinementLogs(workflowId, selector, controller.signal);
      if (!controller.signal.aborted) setView(logs);
    } catch (error) {
      if (controller.signal.aborted) return;
      setView(error instanceof DatasetRequestError && error.status === 404 ? "missing" : "failed");
    }
  }

  /** Open with a fresh read or forget the snapshot. */
  function toggle() {
    if (view === null) return void load();
    pending.current?.abort();
    setView(null);
  }

  let content = null;
  if (view === "loading") {
    content = <p role="status" className="text-muted">Loading logs…</p>;
  } else if (view === "failed") {
    content = <Failure text="Could not load logs." onRetry={load} />;
  } else if (view !== null) {
    content = (
      <>
        {view === "missing" ? <p className="text-warn">Logs not found.</p> : <Snapshot logs={view} />}
        <button type="button" className="button-secondary" onClick={load}>Refresh</button>
      </>
    );
  }

  return (
    <div className="min-w-0 text-[11.5px]">
      <button type="button" className="button-secondary" aria-expanded={view !== null} onClick={toggle}>Logs</button>
      {view !== null && (
        <section aria-label="Refinement logs" className="mt-2 space-y-3 rounded border border-border bg-elev p-3 font-mono [overflow-wrap:anywhere]">
          {content}
        </section>
      )}
    </div>
  );
}
