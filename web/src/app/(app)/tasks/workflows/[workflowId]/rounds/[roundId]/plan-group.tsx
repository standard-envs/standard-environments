import Link from "next/link";
import { Fragment } from "react";

import type { RoundPlan } from "@/data/refinement-client";

import { workflowHref, workflowRoundHref } from "../../../workflow-addresses";

/** The page's heading: a master's group, or the lane and run of a round. */
export function planTitle(round: RoundPlan | undefined): string {
  if (round?.kind === "master") return round.group === null ? "Master plan" : `Master plan of group ${round.group}`;
  return [round?.lane, round?.run].filter(Boolean).join(" · ") || "Plan";
}

/** The plans a master was made from, each a link to its page. */
export function DrawnFrom({ workflowId, sources }: { workflowId: string; sources: RoundPlan["sources"] }) {
  if (sources.length === 0) return null;
  return (
    <p className="break-words text-[11px] text-muted">
      Drawn from{" "}
      {sources.map((source, at) => (
        <Fragment key={source.round}>
          {at > 0 ? " · " : ""}
          <Link className="underline" href={workflowRoundHref(workflowId, source.round)}>
            {source.lane === null ? "An earlier master plan" : source.run ? `${source.lane} (${source.run})` : source.lane}
          </Link>
        </Fragment>
      ))}
    </p>
  );
}

/** What a round's plan has to do with its group: what a master drew from, or the way to the master it went into. */
export function PlanGroup({ workflowId, round }: { workflowId: string; round: RoundPlan }) {
  if (round.status === "plan_in_master") {
    return <Link className="button-secondary inline-block" href={workflowHref(workflowId)}>See the master plan</Link>;
  }
  return <DrawnFrom workflowId={workflowId} sources={round.sources} />;
}
