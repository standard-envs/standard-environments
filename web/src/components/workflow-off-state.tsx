"use client";

import Link from "next/link";

import type { WorkflowLane } from "@/data/workflow-runs-client";

import { formatDayTime } from "./workflow-crumbs";
import { counted } from "./workflow-refinement";

/** Tooltip on controls disabled because the refinement service is not switched on yet. */
export const REFINEMENT_OFF_TITLE = "Refinement is not switched on yet";

/** Level 1 summary from the app's own lane and group counts when the service is off. */
export function offWorkflowSummary(lanes: readonly WorkflowLane[], groupCount: number): string {
  if (lanes.length === 0) {
    return groupCount > 0 ? counted(groupCount, "uploaded group") : "No runs yet.";
  }
  const totalRuns = lanes.reduce((sum, lane) => sum + lane.runs, 0);
  const running = lanes.filter((lane) => lane.newest.ended_at === null).length;
  const live = running > 0 ? ` · ${running} running` : "";
  return `${counted(lanes.length, "lane")} · ${counted(totalRuns, "run")}${live}`;
}

/** Level 2 lane counts from the app's own row when the service is off. */
export function offLaneSummary(lane: WorkflowLane): string {
  const at = formatDayTime(lane.newest.ended_at ?? lane.newest.started_at);
  return `${counted(lane.runs, "run")} · ${at}`;
}

/** Level 2 right-side controls when the service is off; replaced by service records once on. */
export function OffLaneControls({
  settingsHref,
  laneName,
  owned,
}: {
  readonly settingsHref: string;
  readonly laneName: string;
  readonly owned: boolean;
}) {
  return (
    <span className="ml-auto flex flex-wrap items-center gap-2 text-[12px]">
      <Link
        className="button-secondary"
        href={settingsHref}
        aria-label={`Settings for ${laneName}`}
        title={`Open ${laneName}`}
      >
        Settings
      </Link>
      {owned ? (
        <>
          <select
            className="input text-[12px]"
            aria-label="Grouping"
            value="off"
            disabled
            title={REFINEMENT_OFF_TITLE}
            onChange={() => undefined}
          >
            <option value="off">Separate</option>
          </select>
          <label className="flex items-center gap-1.5 text-muted" title={REFINEMENT_OFF_TITLE}>
            <input type="checkbox" checked={false} disabled onChange={() => undefined} />
            On
          </label>
        </>
      ) : null}
    </span>
  );
}

/** Level 3 right-side refinement controls when the service is off; replaced by service records once on. */
export function OffRunControls({ owned }: { readonly owned: boolean }) {
  if (!owned) return null;
  return (
    <span className="flex flex-wrap items-center gap-2 text-[12px]">
      <select
        className="input text-[12px]"
        aria-label="Run CLI"
        value=""
        disabled
        title={REFINEMENT_OFF_TITLE}
        onChange={() => undefined}
      >
        <option value="">On the lane&apos;s CLI</option>
      </select>
      <button type="button" className="button-secondary" disabled title={REFINEMENT_OFF_TITLE}>
        Refine this run
      </button>
      <label className="flex items-center gap-1.5 text-muted" title={REFINEMENT_OFF_TITLE}>
        <input type="checkbox" checked={false} disabled onChange={() => undefined} />
        Refined
      </label>
    </span>
  );
}
