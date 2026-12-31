import { useState } from "react";
import { Chip } from "@/components/ui/chip";
import { RowLink } from "@/components/ui/row-link";
import { SEAT_TASK_MEASURES, type ActorMeasureGroup, type SeatTaskValues, type TeamSeat } from "@/data/analyze-team";
import { displayModelName } from "@/lib/self-hosted";
import type { Model } from "./board-model";
import { ChoiceCard, useCardChoice } from "./card-choices";
import { ActorFacts, MetricGroup, SeatScoreCell, workflowSelect, workflowValue } from "./team-actor-metrics";

/** Extract one task's seat-score rollup fields from sparse seat-task vectors. */
function taskSeatScoreFields(values: SeatTaskValues, index: number) {
  const cov = values.seat_score;
  return {
    seat_score_mean: values.mean.seat_score?.[index] ?? null,
    seat_scored_count: cov?.scored[index] ?? (values.mean.seat_score?.[index] != null ? (values.n[index] ?? 1) : 0),
    seat_used_ungraded_count: cov?.used_ungraded[index] ?? 0,
    seat_not_used_count: cov?.not_used[index] ?? 0,
    seat_unknown_count: cov?.unknown[index] ?? 0,
    seat_conflict_count: cov?.conflict[index] ?? 0,
  };
}

/** Drill into a seat's recorded task means using the stored positions of its sparse vectors. */
function SeatTasks({ tasks, values, name }: { tasks: string[]; values: SeatTaskValues; name: (task: string) => string }) {
  const hasSeatScore = Boolean(values.seat_score) || Boolean(values.mean.seat_score?.some((value) => value != null));
  const columns = Object.entries(SEAT_TASK_MEASURES).filter(([key]) =>
    key !== "seat_score" && values.mean[key]?.some((value) => value != null));
  return <details className="space-y-2 rounded border border-border-soft px-3 py-2">
    <summary className="cursor-pointer text-sm text-accent">By task</summary>
    <div className="overflow-auto"><table aria-label="Seat measures by task" className="w-full whitespace-nowrap text-left text-sm [&_td]:p-2 [&_th]:p-2">
      <thead className="text-muted"><tr><th scope="col">Task</th><th scope="col">Attempts</th>
        {hasSeatScore && <th scope="col">Seat score</th>}
        {columns.map(([key, [label]]) => <th key={key} scope="col">Mean {label.toLowerCase()}</th>)}
      </tr></thead>
      <tbody>{values.n.map((n, index) => {
        const task = tasks[values.task_indices ? values.task_indices[index] : index];
        return task === undefined || n == null ? null : <tr key={task} className="border-t border-border-soft">
          <th scope="row">{name(task)}</th><td>{n}</td>
          {hasSeatScore && <td><SeatScoreCell fields={taskSeatScoreFields(values, index)} /></td>}
          {columns.map(([key, [, unit]]) => <td key={key}>{workflowValue(unit, values.mean[key]?.[index])}</td>)}
        </tr>;
      })}</tbody>
    </table></div>
  </details>;
}

/** The most-used recorded names and the producer's remaining name and call totals. */
function NamedCalls({ title, counts, other }: {
  title: string; counts?: Record<string, number>; other?: { other_count: number; other_calls: number };
}) {
  if (!counts && !other) return null;
  return <details className="space-y-2 rounded border border-border-soft px-3 py-2">
    <summary className="cursor-pointer text-sm text-accent">{title}</summary>
    <dl className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-4 gap-y-1 text-sm">
      {Object.entries(counts ?? {}).sort((a, b) => b[1] - a[1]).map(([name, calls]) =>
        <div key={name} className="contents"><dt className="break-words">{name}</dt><dd>{calls.toLocaleString()}</dd></div>)}
      {other && <div className="contents"><dt>Other ({other.other_count.toLocaleString()} names)</dt><dd>{other.other_calls.toLocaleString()}</dd></div>}
    </dl>
  </details>;
}

/** Show known planned and observed seat runtimes, including drift. */
function SeatRuntime({ row }: { row: TeamSeat }) {
  return <div className="flex flex-wrap gap-4 text-sm">
    <span><b>Planned</b> {[row.planned_cli, displayModelName(row.planned_model), row.planned_reasoning].filter(Boolean).join(" · ") || "–"}</span>
    <span><b>Observed</b> {[row.observed_cli, displayModelName(row.observed_model), row.observed_reasoning].filter(Boolean).join(" · ") || "–"}</span>
    {row.drifted && <Chip tone="warn">Drift observed</Chip>}
  </div>;
}

/** Label the pooled row while keeping its stored step key for selection. */
function stepLabel(row: { step: string; is_other?: true }) {
  return row.is_other ? "Other / overflow" : row.step;
}

/** Select a lineup, seat and stored step independently of the board's chart selection. */
export function TeamMemberBreakdown({ model, steps, team }: { model: Model; steps: boolean; team: boolean }) {
  const [wantedConfig, setConfig] = useState("");
  const [wantedSeat, setSeat] = useState("");
  const [wantedStep, setStep] = useState("");
  const keys = model.order.filter((key) => model.cfg[key].team ||
    model.d.workflow_steps?.some((step) => step.config === key));
  const config = model.cfg[keys.includes(wantedConfig) ? wantedConfig : keys[0]];
  if (!config) return <p role="status" className="text-sm text-muted">No recorded breakdown.</p>;
  const seatRows = model.d.team_seats?.filter((row) => row.config === config.key) ?? [];
  const seatNames = [...new Set([...Object.keys(config.team?.seats ?? {}), ...seatRows.map((row) => row.seat_name)])];
  const seat = seatNames.includes(wantedSeat) ? wantedSeat : seatNames[0];
  const row = seatRows.find((entry) => entry.seat_name === seat);
  const configSteps = model.d.workflow_steps?.filter((entry) => entry.config === config.key) ?? [];
  const stepNames = new Map([...configSteps, ...(row?.steps ?? [])].map((entry) => [entry.step, stepLabel(entry)]));
  const step = stepNames.has(wantedStep) ? wantedStep : "";
  const selectedStep = configSteps.find((entry) => entry.step === step);
  let shownSteps = configSteps;
  if (selectedStep) shownSteps = [selectedStep];
  else if (step) shownSteps = [];
  const seatStep = row?.steps?.find((entry) => entry.step === step);
  const taskPart = model.d.team_seat_tasks?.find((entry) => entry.config === config.key);
  const taskValues = taskPart?.seats[seat];
  return <div className="space-y-4 rounded border border-border-soft bg-panel p-3">
    <div className="flex flex-wrap gap-3">
      <label className="flex items-center gap-2 text-sm">{team ? "Lineup" : "Configuration"}
        <select className={workflowSelect} value={config.key} onChange={(event) => { setConfig(event.target.value); setSeat(""); }}>
          {keys.map((key) => <option key={key} value={key}>{model.label[key]}</option>)}
        </select>
      </label>
      {!!seatNames.length && <label className="flex items-center gap-2 text-sm">Seat
        <select className={workflowSelect} value={seat} onChange={(event) => setSeat(event.target.value)}>
          {seatNames.map((name) => <option key={name}>{name}</option>)}
        </select>
      </label>}
      {steps && !!stepNames.size && <label className="flex items-center gap-2 text-sm">Step
        <select className={workflowSelect} value={step} onChange={(event) => setStep(event.target.value)}>
          <option value="">All steps</option>{[...stepNames].map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select>
      </label>}
    </div>
    <ChoiceCard key={JSON.stringify([config.key, seat, step])} id={JSON.stringify(["team-member", config.key, seat, step])}>
      <BreakdownFigures row={row} seatStep={seatStep} step={step} steps={shownSteps} />
    </ChoiceCard>
    {!step && row && <>
      <NamedCalls title="Skills called" counts={row.skill_names} other={row.skill_names_other} />
      <NamedCalls title="MCP servers called" counts={row.mcp_servers} other={row.mcp_servers_other} />
    </>}
    {!step && taskPart && taskValues && <SeatTasks tasks={taskPart.tasks} values={taskValues} name={model.taskName} />}
    {!!config.trial_ids?.length && <details className="space-y-2 rounded border border-border-soft px-3 py-2">
      <summary className="cursor-pointer text-sm text-accent">Trials for this configuration</summary>
      <ul className="flex flex-wrap gap-2">{config.trial_ids.map((id) => <li key={id}>
        <RowLink className="inline-block break-all rounded border border-border-soft px-2 py-1 text-xs text-accent"
          href={`/trials/${encodeURIComponent(id)}`}>Open trial {id}</RowLink>
      </li>)}</ul>
    </details>}
  </div>;
}

type StepStats = NonNullable<Model["d"]["workflow_steps"]>[number];

/** Show the selected family for the seat and the recorded workflow step rows. */
function BreakdownFigures({ row, seatStep, step, steps }: {
  row?: TeamSeat; seatStep?: NonNullable<TeamSeat["steps"]>[number]; step: string; steps: StepStats[];
}) {
  const [group, choose] = useCardChoice<ActorMeasureGroup>("metrics", "Time and speed");
  const seatMeasures = step ? seatStep : row;
  return <div className="space-y-3">
    {row && <SeatRuntime row={row} />}
    {row && !step && <div aria-label="Seat score" className="flex flex-wrap items-center gap-2 text-sm">
      <b>Seat score</b> <SeatScoreCell fields={row} />
    </div>}
    <MetricGroup group={group} choose={choose} />
    {row && seatMeasures && <ActorFacts row={seatMeasures} group={group} />}
    {row && !seatMeasures && <p role="status" className="text-sm text-muted">No recorded seat measures for this step.</p>}
    {steps.map((entry) => <section key={entry.step} aria-label={stepLabel(entry)} className="space-y-2">
      <h3 className="text-sm font-semibold">{stepLabel(entry)}</h3>
      <ActorFacts row={entry} group={group} />
      {group === "Outcomes and assignment" && entry.dimensions && <dl className="flex flex-wrap gap-4 text-sm">
        {Object.entries(entry.dimensions).map(([key, dimension]) => <div key={key}>
          <dt>{key}</dt><dd>{workflowValue("fraction", dimension.mean)} · {dimension.n} recorded</dd>
        </div>)}
      </dl>}
    </section>)}
  </div>;
}
