import { z } from "zod";

import type { RefinementLane, RefinementLaneOrdering, WorkflowRecords } from "@/data/refinement-client";
import type { WorkflowLane } from "@/data/workflow-runs-client";

const ISO_OFFSET_DATETIME = z.iso.datetime({ offset: true });
const ISO_PARTS = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$/;
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Lowercase a canonical 8-4-4-4-12 hex UUID while keeping non-UUID identifiers exact. */
export function canonicalUuid(value: string): string {
  return UUID_PATTERN.test(value) ? value.toLowerCase() : value;
}

/** One parsed UTC instant preserving exact trimmed fractional digits alongside integer floor ms. */
export interface ExactInstant {
  readonly wholeSecondsMs: number;
  readonly fraction: string;
  readonly ms: number;
}

/** One level-2 lane row pairing a lane name with its optional app lane summary. */
export interface WorkflowLaneEntry {
  readonly name: string;
  readonly lane: WorkflowLane | undefined;
}

/** Parse an offset ISO-8601 timestamp without truncating sub-millisecond digits, or return null. */
export function parseExactInstant(value: string): ExactInstant | null {
  if (!ISO_OFFSET_DATETIME.safeParse(value).success) return null;
  const parts = ISO_PARTS.exec(value);
  if (!parts) return null;
  const wholeSecondsMs = Date.parse(`${parts[1]}${parts[3]}`);
  if (!Number.isFinite(wholeSecondsMs)) return null;
  const fraction = (parts[2] ?? "").replace(/0+$/, "");
  const ms = wholeSecondsMs + Number(fraction.padEnd(3, "0").slice(0, 3));
  return { wholeSecondsMs, fraction, ms };
}

/** Return true when *left* and *right* denote the exact same UTC instant across offsets and zeros. */
export function sameInstant(left: string, right: string): boolean {
  const parsedLeft = parseExactInstant(left);
  const parsedRight = parseExactInstant(right);
  return (
    parsedLeft !== null &&
    parsedRight !== null &&
    parsedLeft.wholeSecondsMs === parsedRight.wholeSecondsMs &&
    parsedLeft.fraction === parsedRight.fraction
  );
}

/** Return true only when *ordering* matches *lane*'s exact workflow, lane, newest ended run and save instant. */
export function matchesLaneOrdering(
  workflowId: string,
  lane: WorkflowLane,
  ordering: RefinementLaneOrdering | null,
): boolean {
  if (ordering === null) return false;
  const { newest } = lane;
  if (canonicalUuid(newest.workflow_id) !== canonicalUuid(workflowId) || newest.lane !== lane.name || newest.ended_at === null) {
    return false;
  }
  if (ordering.run === null || ordering.runId === null || ordering.savedAt === null) {
    return false;
  }
  if (ordering.run !== newest.folder) return false;
  if (canonicalUuid(ordering.runId) !== canonicalUuid(newest.run_id)) return false;
  return sameInstant(newest.ended_at, ordering.savedAt);
}

/** Compute an app lane's millisecond activity from its newest run's last event and end times. */
function appActivityMs(lane: WorkflowLane): number {
  const lastEvent = parseExactInstant(lane.newest.last_event_at)?.ms ?? 0;
  const ended = lane.newest.ended_at ? (parseExactInstant(lane.newest.ended_at)?.ms ?? 0) : 0;
  return Math.max(0, lastEvent, ended);
}

interface RankedLane {
  readonly entry: WorkflowLaneEntry;
  readonly usesHosted: boolean;
  readonly unkeyed: number;
  readonly activityMs: number;
  readonly tieGroup: number;
  readonly withinSourceIndex: number;
}

/** Order level-2 workflow lanes by matched hosted activity while preserving app activity and tie order. */
export function orderWorkflowLanes(
  workflowId: string,
  appLanes: readonly WorkflowLane[],
  records: WorkflowRecords | null,
): WorkflowLaneEntry[] {
  const appNames = new Set(appLanes.map((lane) => lane.name));
  const serviceByName = new Map<string, { readonly record: RefinementLane; readonly index: number }>();
  if (records !== null) {
    records.lanes.forEach((record, index) => {
      if (!serviceByName.has(record.name)) serviceByName.set(record.name, { record, index });
    });
  }

  const ranked: RankedLane[] = appLanes.map((lane, appIndex) => {
    const hosted = serviceByName.get(lane.name);
    const ordering = hosted?.record.ordering ?? null;
    if (hosted !== undefined && ordering !== null && matchesLaneOrdering(workflowId, lane, ordering)) {
      return {
        entry: { name: lane.name, lane },
        usesHosted: true,
        unkeyed: 0,
        activityMs: ordering.activityMs,
        tieGroup: 1,
        withinSourceIndex: hosted.index,
      };
    }
    return {
      entry: { name: lane.name, lane },
      usesHosted: false,
      unkeyed: 0,
      activityMs: appActivityMs(lane),
      tieGroup: 0,
      withinSourceIndex: appIndex,
    };
  });

  for (const { record, index } of serviceByName.values()) {
    if (appNames.has(record.name)) continue;
    const { ordering } = record;
    ranked.push({
      entry: { name: record.name, lane: undefined },
      usesHosted: ordering !== null,
      unkeyed: ordering === null ? 1 : 0,
      activityMs: ordering?.activityMs ?? 0,
      tieGroup: 1,
      withinSourceIndex: index,
    });
  }

  if (records === null || !ranked.some((item) => item.usesHosted)) {
    return ranked.map((item) => item.entry);
  }

  return ranked
    .slice()
    .sort(
      (left, right) =>
        left.unkeyed - right.unkeyed ||
        right.activityMs - left.activityMs ||
        left.tieGroup - right.tieGroup ||
        left.withinSourceIndex - right.withinSourceIndex,
    )
    .map((item) => item.entry);
}
