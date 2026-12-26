"use client";

import Link from "next/link";

import {
  workflowLaneHref,
  workflowSettingsHref,
} from "@/app/(app)/tasks/workflows/workflow-addresses";
import { Chip } from "@/components/ui/chip";
import type { WorkflowRecords } from "@/data/refinement-client";
import type { WorkflowLane } from "@/data/workflow-runs-client";
import { cn } from "@/lib/utils";

import { isOn, LaneHeading } from "./workflow-lane-controls";
import { OffLaneControls, offLaneSummary } from "./workflow-off-state";

/** One lane row on level 2: links to level 3, draws service records when on, or app counts when off. */
export function WorkflowLaneRow({
  workflowId,
  userId,
  name,
  lane,
  records,
  owned,
  linked,
  serviceOn,
}: {
  readonly workflowId: string;
  readonly userId: string;
  readonly name: string;
  /** Present for lanes with app runs; undefined for service-only lanes with no runs yet. */
  readonly lane?: WorkflowLane;
  readonly records: WorkflowRecords | null;
  readonly owned: boolean;
  readonly linked: boolean;
  /** Whether the workflow has the refinement service configured. */
  readonly serviceOn: boolean;
}) {
  const laneHref = workflowLaneHref(workflowId, name);
  const running = lane !== undefined && lane.newest.ended_at === null;
  const off = records ? !isOn(records, name) : !serviceOn;
  const title = (
    <Link className="min-w-0 break-words text-[13px] font-medium text-accent hover:underline" href={laneHref}>
      {name}
    </Link>
  );
  const serviceSettings =
    owned && serviceOn ? (
      <Link
        className="button-secondary"
        href={workflowSettingsHref(workflowId, name)}
        aria-label={`${name} settings`}
      >
        Settings
      </Link>
    ) : null;

  return (
    <li
      aria-label={`${name} lane`}
      className={cn("surface-card px-4 py-3", off && "opacity-60")}
    >
      {records ? (
        <LaneHeading
          workflowId={workflowId}
          userId={userId}
          name={name}
          runs={lane ? [lane.newest] : []}
          records={records}
          owned={owned}
          linked={linked}
          title={title}
          running={running}
          extra={serviceSettings}
        />
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          {title}
          {running ? <Chip tone="accent">running</Chip> : null}
          {lane ? (
            <span className="font-mono text-[10.5px] text-faint">{offLaneSummary(lane)}</span>
          ) : null}
          {serviceOn ? (
            serviceSettings ? <span className="ml-auto">{serviceSettings}</span> : null
          ) : (
            <OffLaneControls settingsHref={laneHref} laneName={name} owned={owned} />
          )}
        </div>
      )}
    </li>
  );
}
