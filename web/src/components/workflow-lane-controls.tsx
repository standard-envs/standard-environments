"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ReactNode } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { Chip, type ChipProps } from "@/components/ui/chip";
import {
  isOver,
  isWorking,
  recordsOf,
  refinementKeys,
  saveRefinementSetting,
  switchLane,
  type RefinementLane,
  type WorkflowRecords,
} from "@/data/refinement-client";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import { recordWriteRefusal } from "@/lib/zero-revocation-gate";

import { counted, refusalOf, useSwitchedOn } from "./workflow-refinement";
import { reasonText } from "./workflow-round";

/** A lane's status in its own color; an off lane has none, the switch says it. */
export const LANE_CHIPS: Readonly<Record<string, readonly [string, ChipProps["tone"]]>> = {
  no_runs: ["No runs yet", "neutral"],
  skipped: ["Skipped", "neutral"],
  saving: ["Being saved", "neutral"],
  waiting: ["Waiting", "neutral"],
  importing: ["Importing", "accent"],
  working: ["Working", "accent"],
  done: ["Done", "ok"],
  failed: ["Failed", "err"],
};

/** The words of the local dashboard for how a lane's plan is grouped. */
export const GROUPING: Readonly<Record<string, string>> = { on: "Group", review: "Group after review", off: "Separate" };

/** Whether the lane reads on; one the service has no record of is off. */
export function isOn(records: WorkflowRecords, lane: string): boolean {
  return records.lanes.find((each) => each.name === lane)?.on ?? false;
}

/** Whether "Hide the lanes that are off" leaves a lane out: it is off, and nothing of it runs or waits for its owner. */
export function hideable(
  lane: {
    readonly name: string;
    readonly runs: readonly { readonly ended_at: string | null }[];
    readonly hasOpenRun?: boolean;
  },
  records: WorkflowRecords,
): boolean {
  if (isOn(records, lane.name)) return false;
  if (lane.hasOpenRun || lane.runs.some((run) => run.ended_at === null)) return false;
  // An import runs before its round exists.
  if ((records.runs ?? []).some((run) => run.lane === lane.name && run.importingSince !== null)) return false;
  // A plan the group holds, or one a master still at work drew from, is reviewed on that master.
  if (records.workflow?.group?.done.some((member) => member.lane === lane.name)) return false;
  const mastered = (records.rounds ?? []).some(
    (round) => round.kind === "master" && !isOver(round.status) && round.sources.some((source) => source.lane === lane.name),
  );
  if (mastered) return false;
  return (records.rounds ?? []).every((round) => round.lane !== lane.name || isOver(round.status));
}

/** What a lane that was just turned on is doing, by the records the service answered that press with. */
function doing(records: WorkflowRecords, lane: string, loaded: readonly Pick<WorkflowRun, "folder" | "name">[], linked: boolean): string {
  const working = new Set((records.rounds ?? []).filter((round) => isWorking(round.status)).map((round) => round.id));
  const runs = (records.runs ?? []).filter((run) => run.lane === lane);
  const current = runs.find((run) => run.importingSince !== null || (run.round !== null && working.has(run.round)));
  // The app's name for that folder; the folder itself while its run isn't among the pages loaded.
  if (current) return `Working on ${loaded.find((run) => run.folder === current.folder)?.name ?? current.folder}.`;
  const next = records.lanes.find((each) => each.name === lane)?.nextRun;
  const waiting = runs.find((run) => run.folder === next)?.waiting;
  return waiting ? reasonText(waiting, linked) : "Nothing starts now. The next run the workflow reports as ended will.";
}

/** A lane's heading: its name, status and counts, and for the owner its grouping and On switch. */
export function LaneHeading({ workflowId, userId, name, runs, records, owned, linked, title, runningLabel, extra, trailing, details, hideStatus = false, compact = false, disabled = false }: {
  workflowId: string;
  userId: string;
  name: string;
  /** The lane's runs loaded so far. */
  runs: readonly WorkflowRun[];
  records: WorkflowRecords;
  owned: boolean;
  /** Whether this lane has a linked repository. */
  linked: boolean;
  /** Custom title element (for example, a link to level 3); defaults to a plain heading. */
  title?: ReactNode;
  /** Accurate state label for the newest run when open (never inferred across older runs). */
  runningLabel?: string;
  /** Extra right-side control placed before Grouping and On (for example, a Settings link). */
  extra?: ReactNode;
  /** Additional control shown after the lane's own controls. */
  trailing?: ReactNode;
  /** Level 2's own metadata lines, shown under the refinement counts. */
  details?: ReactNode;
  /** Leave out the lane's own status chip where its round's chip says more. */
  hideStatus?: boolean;
  /** Level 2's two-column row; the collected runs keep the single wrapping line. */
  compact?: boolean;
  /** Disable the lane's grouping and On switch while its owner deletes it. */
  disabled?: boolean;
}) {
  const record: RefinementLane | undefined = records.lanes.find((each) => each.name === name);
  const client = useQueryClient();
  const key = refinementKeys.workflow(userId, workflowId);
  const flip = useMutation({
    mutationFn: (on: boolean) => switchLane(workflowId, name, on),
    /** Read again, not kept: this answer may be older than what the page holds, another press having answered first. */
    onSuccess: () => client.invalidateQueries({ queryKey: key }),
  });
  const group = useMutation({
    mutationFn: (value: string) => saveRefinementSetting(workflowId, "group", value, name),
    onError: (error) => recordWriteRefusal(client, [...refinementKeys.settings(userId, workflowId), name], error),
    /** Stays "Saving…" until the workflow is read again. */
    onSuccess: () => client.invalidateQueries({ queryKey: key }),
  });
  const on = isOn(records, name);
  // The press's answer, shown below only while the records held now still give the same sentence.
  const said = flip.isSuccess && flip.variables && on ? doing(recordsOf([flip.data], workflowId), name, runs, linked) : null;
  const [label, tone] = record && record.status !== "off" ? (LANE_CHIPS[record.status] ?? [record.status, "neutral"]) : [];
  const starts = useSwitchedOn("workflow-refinement", owned);
  // A lane the service has no record of has no buttons to offer, and its owner may still turn it on.
  const switchable = owned && (record ? record.switchAction !== null : starts);
  const grouping = record?.groupAction;
  const choices = grouping ? [...new Set([...grouping.choices, record.grouping])] : [];
  let groupingControl: ReactNode = null;
  if (owned && grouping && record) {
    groupingControl = (
      <select
        className={compact ? "input h-8 w-auto text-[12px]" : "input text-[12px]"}
        aria-label="Grouping"
        value={record.grouping}
        disabled={disabled || group.isPending || !grouping.enabled}
        onChange={(event) => {
          // An earlier refusal is not about this change.
          if (flip.isError) flip.reset();
          group.mutate(event.target.value);
        }}
      >
        {choices.map((choice) => (
          <option key={choice} value={choice}>{GROUPING[choice] ?? choice}</option>
        ))}
      </select>
    );
  } else if (record) {
    groupingControl = <span className="text-muted">{GROUPING[record.grouping] ?? record.grouping}</span>;
  }
  return (
    <div className="space-y-1">
      <div className={compact ? "grid gap-x-4 gap-y-2 sm:grid-cols-[minmax(0,1fr)_auto]" : "flex flex-wrap items-center gap-2"}>
        <div className={compact ? "min-w-0 space-y-1" : "contents"}>
          <div className={compact ? "flex flex-wrap items-center gap-2" : "contents"}>
            {title ?? <h4 className="font-mono text-[10.5px] text-muted">{name}</h4>}
            {runningLabel ? <Chip tone="accent">{runningLabel}</Chip> : null}
            {label && !hideStatus ? <Chip tone={tone}>{label}</Chip> : null}
          </div>
          {record ? (
            <span className={compact ? "block text-xs leading-snug text-muted" : "font-mono text-[10.5px] text-faint"}>
              {compact ? <span>Refinement: </span> : null}{counted(record.runs, "run")} · {record.open} not refined yet
            </span>
          ) : null}
          {details}
        </div>
        <span className={compact ? "flex flex-wrap items-center gap-2 self-start text-[12px]" : "ml-auto flex flex-wrap items-center gap-2 text-[12px]"}>
          {extra}
          {groupingControl}
          {group.isPending ? <span className="text-muted">Saving…</span> : null}
          {switchable ? (
            <label className={compact ? "flex min-h-8 items-center gap-1.5" : "flex items-center gap-1.5"}>
              <input
                type="checkbox"
                checked={on}
                disabled={disabled || flip.isPending || record?.switchAction?.enabled === false}
                onChange={(event) => {
                  if (group.isError) group.reset();
                  flip.mutate(event.target.checked);
                }}
              />
              {flip.isPending ? "Saving…" : "On"}
            </label>
          ) : (
            <span className="text-muted">{on ? "On" : "Off"}</span>
          )}
          {trailing}
        </span>
      </div>
      {said !== null && said === doing(records, name, runs, linked) ? <p className="text-[11px] text-muted"><CreditRefusalText text={said} /></p> : null}
      {owned && record?.switchAction?.whyNot ? <p className="text-[11px] text-faint">{record.switchAction.whyNot}</p> : null}
      {owned && grouping?.whyNot ? <p className="text-[11px] text-faint">{grouping.whyNot}</p> : null}
      {flip.isError ? <p role="alert" className="text-[11.5px] text-err"><CreditRefusalText text={refusalOf(flip.error)} /></p> : null}
      {group.isError ? <p role="alert" className="text-[11.5px] text-err"><CreditRefusalText text={refusalOf(group.error)} /></p> : null}
    </div>
  );
}

/** The owner's "Hide the lanes that are off", saved for the workflow. */
export function HideOffLanes({ workflowId, userId, hideOff, count }: { workflowId: string; userId: string; hideOff: boolean; count?: number }) {
  const client = useQueryClient();
  const save = useMutation({
    mutationFn: (hide: boolean) => saveRefinementSetting(workflowId, "hide_off", hide ? "on" : "off"),
    onError: (error) => recordWriteRefusal(client, [...refinementKeys.settings(userId, workflowId), ""], error),
    /** Stays "Saving…" until the workflow is read again. */
    onSuccess: () => client.invalidateQueries({ queryKey: refinementKeys.workflow(userId, workflowId) }),
  });
  let label = "Hide the lanes that are off";
  if (count === 1) label = "Hide 1 inactive lane that is off";
  else if (count) label = `Hide ${count} inactive lanes that are off`;
  return (
    <div className="space-y-1">
      <label className="flex items-center gap-1.5 text-[12px]">
        <input type="checkbox" checked={hideOff} disabled={save.isPending} onChange={(event) => save.mutate(event.target.checked)} />
        {save.isPending ? "Saving…" : label}
      </label>
      {save.isError ? <p role="alert" className="text-[11.5px] text-err">{refusalOf(save.error)}</p> : null}
    </div>
  );
}
