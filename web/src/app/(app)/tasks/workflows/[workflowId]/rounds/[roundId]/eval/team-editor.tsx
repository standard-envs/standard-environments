"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import { useState, type ReactNode } from "react";

import { TerminalBlock } from "@/components/ui/terminal-block";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  checkEvalTeam,
  type EvalField,
  type EvalTeamCheck,
  type EvalTeamMember,
  type EvalTeamOverrides,
  type EvalTeamProblem,
} from "@/data/refinement-client";

const INPUT = "input w-full min-w-0 text-[12px]";
const GRID = "grid min-w-0 gap-2 sm:grid-cols-2";
const MEMBER_TEXT = [
  ["name", "Name"],
  ["cli", "CLI"],
  ["seat", "Seat"],
  ["role", "Role"],
  ["model", "Model"],
  ["reasoning", "Reasoning"],
  ["plugins", "Plugin aliases"],
  ["may_message", "May message"],
] as const;
const LIMITS = [
  ["timeout_sec", "Team time limit (seconds)"],
  ["setup_timeout_sec", "Setup time limit (seconds)"],
] as const;
const NEW_MEMBER: EvalTeamMember = {
  name: "", cli: "", seat: "", model: "", reasoning: "", plugins: "",
  start: "now", may_message: "", role: "", command: "", ends_run: false,
};

interface Props {
  userId: string;
  workflowId: string;
  roundId: string;
  commit: string;
  disabled: boolean;
  draft?: EvalTeamOverrides;
  timing: ReturnType<typeof teamTiming>;
  legacyLimit: ReactNode;
  startProblems?: EvalTeamProblem[];
  onEdit: (patch: EvalTeamOverrides) => void;
}

/** Validate the active limits and convert an accepted legacy minute value for team checks. */
export function teamTiming(draft: EvalTeamOverrides | undefined, minuteField: EvalField | undefined, minuteValue: string | number | boolean) {
  let overrides = draft;
  let minuteProblem: string | null = null;
  if (draft?.timeout_sec === undefined && minuteField && minuteValue !== "") {
    const minutes = Number(minuteValue);
    if (!Number.isInteger(minutes)) {
      minuteProblem = "Enter the team time limit in whole minutes.";
    } else if (minuteField.minimum !== undefined && minutes < minuteField.minimum) {
      minuteProblem = `Enter at least ${minuteField.minimum} minutes.`;
    } else if (minuteField.maximum !== undefined && minutes > minuteField.maximum) {
      minuteProblem = `Enter at most ${minuteField.maximum} minutes.`;
    } else {
      overrides = { ...draft, timeout_sec: minutes * 60 };
    }
  }
  const secondsProblem = LIMITS.some(([field]) => {
    const value = overrides?.[field];
    return value != null && !Number.isInteger(value);
  });
  return { overrides, minuteProblem, secondsProblem, valid: !minuteProblem && !secondsProblem };
}

/** Read the linked team once, then check only when the owner asks. */
export function TeamEditor({
  userId, workflowId, roundId, commit, disabled, draft, timing, legacyLimit, startProblems, onEdit,
}: Props) {
  const [editing, setEditing] = useState(false);
  const [correctingMinutes, setCorrectingMinutes] = useState(false);
  const open = editing || draft !== undefined;
  const base = useQuery({
    queryKey: ["eval-team-base", userId, workflowId, roundId, commit],
    queryFn: ({ signal }) => checkEvalTeam(workflowId, roundId, commit, undefined, signal),
    enabled: open,
    staleTime: Infinity,
    retry: false,
  });
  const check = useMutation({
    mutationFn: (overrides: EvalTeamOverrides | undefined) => checkEvalTeam(workflowId, roundId, commit, overrides),
  });
  const { overrides } = timing;
  const current = !check.isIdle && JSON.stringify(check.variables) === JSON.stringify(overrides);
  const checked = current ? check.data : overrides === undefined ? base.data : undefined;
  const error = base.error ?? (current ? check.error : null);
  const problems = startProblems ?? checked?.problems ?? base.data?.problems ?? [];

  if (!open) {
    return (
      <>
        <button type="button" className="button-secondary" disabled={disabled} onClick={() => setEditing(true)}>Edit team</button>
        {legacyLimit}
      </>
    );
  }

  const linked = base.data?.linked_plugins ?? [];
  const original = base.data?.draft;
  if (!original) {
    return (
      <div className="space-y-2">
        {base.isFetching ? <p role="status" className="text-[12px] text-muted">Loading team…</p> : null}
        {base.isError ? (
          <div className="flex flex-wrap items-center gap-2">
            <p role="alert" className="text-[12px] text-err">{checkFailure(base.error)}</p>
            <button type="button" className="button-secondary" onClick={() => void base.refetch()}>Retry team check</button>
          </div>
        ) : null}
        <Problems problems={problems} />
        {legacyLimit}
      </div>
    );
  }

  const plugins = draft?.plugins ?? original.plugins;
  const members = draft?.members ?? original.members;
  const limits = {
    timeout_sec: overrides?.timeout_sec === undefined ? original.timeout_sec : overrides.timeout_sec,
    setup_timeout_sec: draft?.setup_timeout_sec === undefined ? original.setup_timeout_sec : draft.setup_timeout_sec,
  };
  return (
    <fieldset disabled={disabled} className="min-w-0 space-y-3">
      <legend className="sr-only">Team overrides</legend>
      <div className="space-y-2">
        <h3 className="text-[12.5px] font-medium">Plugins</h3>
        {plugins.map((plugin, row) => (
          <fieldset key={row} className="min-w-0 space-y-2 rounded-md border border-border p-2">
            <legend className="px-1 text-[12px] text-muted">Plugin {row + 1}</legend>
            <div className={GRID}>
              <TextField
                label="Alias"
                value={plugin.name}
                onValue={(name) => onEdit({ plugins: plugins.map((entry, index) => index === row ? { ...entry, name } : entry) })}
              />
              <label className="grid min-w-0 gap-1 text-[12px] text-muted">
                Linked folder
                <select
                  className={INPUT}
                  value={linked.some(({ source }) => source === plugin.source) ? plugin.source : ""}
                  onChange={(event) => onEdit({ plugins: plugins.map((entry, index) =>
                    index === row ? { ...entry, source: event.target.value } : entry,
                  ) })}
                >
                  <option value="" disabled>Choose a linked folder</option>
                  {linked.map(({ source }) => <option key={source} value={source}>{source}</option>)}
                </select>
              </label>
            </div>
            <Problems problems={problems.filter((problem) => inRow(problem, "plugins", row))} />
            <button type="button" className="button-secondary" onClick={() => onEdit({ plugins: plugins.filter((_, index) => index !== row) })}>
              Remove plugin
            </button>
          </fieldset>
        ))}
        {linked[0] ? (
          <button type="button" className="button-secondary" onClick={() => onEdit({ plugins: [...plugins, linked[0]] })}>Add plugin</button>
        ) : null}
      </div>
      <div className="space-y-2">
        <h3 className="text-[12.5px] font-medium">Members</h3>
        {members.map((member, row) => (
          <MemberRow
            key={row}
            member={member}
            row={row}
            problems={problems.filter((problem) => inRow(problem, "members", row))}
            command={startProblems ? undefined : checked?.commands.find((entry) => entry.row === row)}
            onEdit={(patch) => onEdit({ members: members.map((entry, index) => index === row ? { ...entry, ...patch } : entry) })}
            onRemove={() => onEdit({ members: members.filter((_, index) => index !== row) })}
          />
        ))}
        <button type="button" className="button-secondary" onClick={() => onEdit({ members: [...members, NEW_MEMBER] })}>Add member</button>
      </div>
      <div className={GRID}>
        {LIMITS.map(([field, label]) => field === "timeout_sec" && (timing.minuteProblem || correctingMinutes) ? (
          <div key={field} onFocus={() => setCorrectingMinutes(true)} onBlur={() => setCorrectingMinutes(false)}>
            {legacyLimit}
          </div>
        ) : (
          <div key={field} className="min-w-0 space-y-1">
            <label className="grid min-w-0 gap-1 text-[12px] text-muted">
              {label}
              <input
                type="number"
                step={1}
                className={INPUT}
                value={limits[field] ?? ""}
                onChange={(event) => onEdit({ [field]: event.target.value ? event.target.valueAsNumber : null })}
              />
            </label>
            <Problems problems={problems.filter((problem) => problem.field === field)} />
          </div>
        ))}
      </div>
      <Problems problems={problems.filter((problem) =>
        !LIMITS.some(([field]) => field === problem.field)
        && !plugins.some((_, row) => inRow(problem, "plugins", row))
        && !members.some((_, row) => inRow(problem, "members", row)),
      )} />
      {error ? <p role="alert" className="text-[12px] text-err">{checkFailure(error)}</p> : null}
      {timing.secondsProblem ? <p role="alert" className="text-[12px] text-err">Enter time limits in whole seconds.</p> : null}
      <button
        type="button"
        className="button-secondary"
        disabled={check.isPending || !timing.valid}
        onClick={() => check.mutate(overrides)}
      >
        {check.isPending ? "Checking…" : "Check team"}
      </button>
    </fieldset>
  );
}

/** The service's refusal, or a retryable read failure. */
function checkFailure(error: Error): string {
  return error instanceof DatasetRequestError && error.status === 409 ? error.message : "Could not check the team.";
}

/** Whether the service identified this exact row in the named section. */
function inRow(problem: EvalTeamProblem, section: string, row: number): boolean {
  return problem.row === row && (problem.field === section || problem.field.startsWith(`${section}.`));
}

/** Render service diagnostics adjacent to their controls. */
function Problems({ problems }: { problems: EvalTeamProblem[] }) {
  return problems.length ? (
    <ul role="alert" className="break-words text-[12px] text-err">
      {problems.map(({ summary }, index) => <li key={index}>{summary}</li>)}
    </ul>
  ) : null;
}

/** One labeled text control. */
function TextField({ label, value, onValue }: { label: string; value: string; onValue: (value: string) => void }) {
  return (
    <label className="grid min-w-0 gap-1 text-[12px] text-muted">
      {label}
      <input className={INPUT} value={value} onChange={(event) => onValue(event.target.value)} />
    </label>
  );
}

/** The roster controls and the server's command for one submitted row. */
function MemberRow({ member, row, problems, command, onEdit, onRemove }: {
  member: EvalTeamMember;
  row: number;
  problems: EvalTeamProblem[];
  command?: EvalTeamCheck["commands"][number];
  onEdit: (patch: Partial<EvalTeamMember>) => void;
  onRemove: () => void;
}) {
  return (
    <fieldset className="min-w-0 space-y-2 rounded-md border border-border p-2">
      <legend className="px-1 text-[12px] text-muted">Member {row + 1}</legend>
      <div className={GRID}>
        {MEMBER_TEXT.map(([field, label]) => (
          <TextField key={field} label={label} value={member[field]} onValue={(value) => onEdit({ [field]: value })} />
        ))}
        <label className="grid min-w-0 gap-1 text-[12px] text-muted">
          Starts
          <select className={INPUT} value={member.start || "now"} onChange={(event) => onEdit({ start: event.target.value })}>
            <option value="now">At once</option>
            <option value="on_message">On message</option>
          </select>
        </label>
        <label className="flex items-center gap-2 self-end py-2 text-[12px] text-muted">
          <input type="checkbox" checked={member.ends_run} onChange={(event) => onEdit({ ends_run: event.target.checked })} />
          Ends the run
        </label>
      </div>
      <label className="grid min-w-0 gap-1 text-[12px] text-muted">
        Command template
        <textarea className={INPUT} value={member.command} onChange={(event) => onEdit({ command: event.target.value })} />
      </label>
      {command ? (
        <div className="min-w-0 rounded-md border border-border p-2 text-[12px]">
          <p className="text-muted">Effective command</p>
          {command.kind === "harness" ? (
            <p>The harness supplies this command.</p>
          ) : (
            <TerminalBlock wrap>{command.command}</TerminalBlock>
          )}
        </div>
      ) : null}
      <Problems problems={problems} />
      <button type="button" className="button-secondary" onClick={onRemove}>Remove member</button>
    </fieldset>
  );
}
