"use client";

import { ChevronRight } from "lucide-react";
import { type ReactNode, useState } from "react";

import { Chip, type ChipProps } from "@/components/ui/chip";
import { counted } from "@/components/workflow-refinement";
import type { EvalReasons, EvalRound, RoundChecks, RoundTrial } from "@/data/refinement-client";
import { cn, formatSeconds, formatUsd } from "@/lib/utils";

import { plain } from "../../evals-list";

/** What a round's result reads as: a failed, a held and an accepted one differ in word and color. */
const ROUND_WORDS: Readonly<Record<string, readonly [string, ChipProps["tone"]]>> = {
  accepted: ["Accepted", "ok"],
  held: ["Held for you", "warn"],
  rejected: ["Rejected", "err"],
  infra_failed: ["Could not run", "err"],
  cancelled: ["Cancelled", "neutral"],
};

/** How a trial ended, which is also why one has no number. */
const TRIAL_WORDS: Readonly<Record<string, string>> = {
  scored: "Scored",
  no_score: "No score",
  exception: "Stopped with an error",
  timed_out: "Timed out",
  grader_errors: "Grader reported errors",
};

const TRIAL_HEADS: Readonly<Record<string, string>> = { nop: "NOP", oracle: "Oracle", team: "Team" };

/** How a trial ended, as words; "Not run" for one with no record. */
function ended(trial: RoundTrial | undefined): string {
  return trial ? (TRIAL_WORDS[trial.status] ?? plain(trial.status)) : "Not run";
}

/** One gate round: its result on one line, and what it ran once opened. A held one starts open. */
export function RoundLine({ round, label, team, why }: {
  round: EvalRound;
  label: string;
  team: boolean;
  /** The round's problems and failed criteria in words, once read. */
  why?: EvalReasons["rounds"][number];
}) {
  // Review note: a finished round's verdict is saved once and can only turn to rejected later, so a
  // line never becomes held while it is mounted, and its first status says whether it starts open.
  const [open, setOpen] = useState(round.status === "held");
  const [words, tone] = ROUND_WORDS[round.status] ?? [plain(round.status), "neutral" as const];
  return (
    <li>
      <button type="button" aria-expanded={open} className="inline-flex items-baseline gap-1" onClick={() => setOpen(!open)}>
        <ChevronRight aria-hidden className={cn("size-3 self-center text-faint", open && "rotate-90")} />
        {label}
      </button>{" "}
      <Chip tone={tone}>{words}</Chip>
      {round.reason !== null ? (
        <>
          {" "}<span className="break-words text-muted">{round.reason}</span>
          {" "}<span className="break-all font-mono text-[11px] text-faint">{round.code}</span>
        </>
      ) : null}
      {open ? <RoundSteps round={round} team={team} why={why} /> : null}
    </li>
  );
}

/** The round's steps in the order the gate runs them. */
function RoundSteps({ round, team, why }: { round: EvalRound; team: boolean; why?: EvalReasons["rounds"][number] }) {
  const { checks, coverage } = round;
  const teamTrial = round.trials.find((trial) => trial.agent === "team");
  const agents = team || teamTrial ? ["nop", "oracle", "team"] : ["nop", "oracle"];
  return (
    <div className="mb-2 ml-4 mt-1 space-y-2 border-l border-border pl-3">
      {why && why.problems.length > 0 ? (
        <Step name="Problems">
          {why.problems.map((line, at) => (
            // Two problems may read the same.
            <span key={`${at} ${line}`} className="block whitespace-pre-wrap">{line}</span>
          ))}
        </Step>
      ) : null}
      {why && why.criteria.length > 0 ? (
        <Step name="Failed criteria">
          {why.criteria.map((criterion, at) => (
            // Both reviews can fail a criterion of one name.
            <span key={`${at} ${criterion.id}`} className="block whitespace-pre-wrap">{`${criterion.id}: ${criterion.explanation}`}</span>
          ))}
        </Step>
      ) : null}
      <Step name="Lint">{lintWords(checks.lint)}</Step>
      <Step name="Task review">{reviewWords(checks.check)}</Step>
      <Scores agents={agents} trials={round.trials} />
      <StepScores agents={agents} trials={round.trials} />
      <Step name="Review of runs">{reviewWords(checks.analyze)}</Step>
      {agents.includes("team") ? <TeamRun trial={teamTrial} /> : null}
      {checks.report.length > 0 ? (
        <details>
          <summary className="cursor-pointer text-muted">Build report</summary>
          <ul className="mt-1 space-y-0.5">
            {checks.report.map((row, at) => (
              // A report row has no id, and two checks may read the same.
              <li key={`${at} ${row.check}`} className="break-words">{`${row.check} · ${row.result}`}</li>
            ))}
          </ul>
        </details>
      ) : null}
      {coverage ? (
        <Step name="Rubric coverage">
          {`${coverage.mapped} mapped, ${coverage.partial} partial, ${coverage.excluded} excluded, ${coverage.invalid} invalid`}
        </Step>
      ) : null}
      {round.notes.length > 0 ? (
        <Step name="Notes">
          {round.notes.map((note, at) => (
            // Two notes of one kind read the same.
            <span key={`${at} ${note}`} className="block">{note}</span>
          ))}
        </Step>
      ) : null}
    </div>
  );
}

/** One step of a round: its name, and what it came to. */
function Step({ name, children }: { name: string; children: ReactNode }) {
  return (
    <div className="grid grid-cols-[6.5rem_minmax(0,1fr)] gap-2">
      <span className="text-muted">{name}</span>
      <div className="break-words">{children}</div>
    </div>
  );
}

/** What lint came to, with the rules it found broken. */
function lintWords({ status, count, rules }: RoundChecks["lint"]): string {
  if (status === "not_run") return "Not run";
  // A rule whose name the service may not show is left out of the list, so it can be empty.
  if (status === "findings") return [counted(count, "finding"), rules.join(", ")].filter(Boolean).join(": ");
  return status === "clean" ? "Clean" : plain(status);
}

/** A review's criteria counted by outcome, with the failed ones named. */
function reviewWords(criteria: RoundChecks["check"]): string {
  if (criteria.length === 0) return "No result";
  const counts = new Map<string, number>();
  for (const { outcome } of criteria) {
    const words = outcome === null ? "no outcome" : plain(outcome);
    counts.set(words, (counts.get(words) ?? 0) + 1);
  }
  const tally = Array.from(counts, ([words, count]) => `${count} ${words}`).join(", ");
  const failed = criteria.filter((each) => each.outcome === "fail").map((each) => each.id);
  return failed.length > 0 ? `${tally}: ${failed.join(", ")}` : tally;
}

/** Each dimension's score by trial, the net `reward` first; a cell with no number says why. */
function Scores({ agents, trials }: { agents: readonly string[]; trials: readonly RoundTrial[] }) {
  const columns = agents.map((agent) => ({ agent, trial: trials.find((trial) => trial.agent === agent) }));
  const scored = columns.flatMap(({ trial }) => trial?.scores.map((score) => score.dimension) ?? []);
  const names = [...new Set(scored)].sort((a, b) => Number(b === "reward") - Number(a === "reward"));
  /** Scores from a trial that did not simply finish are not read without saying so. */
  const unclean = columns.some(({ trial }) => trial && trial.scores.length > 0 && trial.status !== "scored");
  return (
    <table aria-label="Scores" className="w-full max-w-md border-collapse text-left">
      <thead>
        <tr>
          <th className="py-0.5 pr-2 font-normal text-muted">Score</th>
          {columns.map(({ agent }) => (
            <th key={agent} className="py-0.5 pr-2 font-normal text-muted">{TRIAL_HEADS[agent]}</th>
          ))}
        </tr>
      </thead>
      <tbody className="font-mono text-[11px]">
        {names.map((name) => (
          <tr key={name}>
            <th className="break-all py-0.5 pr-2 font-normal">{name}</th>
            {columns.map(({ agent, trial }) => {
              const found = trial?.scores.find((score) => score.dimension === name);
              // Review note: a trial's record says "scored" only when it has scores, so a column with
              // none never reads "Scored" here.
              const without = trial && trial.scores.length > 0 ? "—" : ended(trial);
              return <td key={agent} className="py-0.5 pr-2">{found ? found.value.toFixed(2) : without}</td>;
            })}
          </tr>
        ))}
        {names.length === 0 || unclean ? (
          <tr>
            <th className="py-0.5 pr-2 font-sans font-normal text-muted">Result</th>
            {columns.map(({ agent, trial }) => (
              <td key={agent} className="py-0.5 pr-2">{ended(trial)}</td>
            ))}
          </tr>
        ) : null}
      </tbody>
    </table>
  );
}

/** Per-step dimension scores for multi-step trials, scrolled horizontally on narrow screens. */
function StepScores({ agents, trials }: { agents: readonly string[]; trials: readonly RoundTrial[] }) {
  const withSteps = agents
    .map((agent) => ({ agent, steps: trials.find((trial) => trial.agent === agent)?.steps ?? [] }))
    .filter((entry) => entry.steps.length > 0);
  const count = Math.max(0, ...withSteps.map((entry) => entry.steps.length));
  if (count === 0) return null;
  const dims = [...new Set(withSteps.flatMap((entry) => entry.steps.flatMap((step) => step.map((score) => score.dimension))))]
    .sort((a, b) => Number(b === "reward") - Number(a === "reward"));
  const columns = Array.from({ length: count }, (_, step) => step)
    .flatMap((step) => withSteps.map(({ agent, steps }) => ({
      key: `${agent}-${step}`,
      label: `${TRIAL_HEADS[agent] ?? plain(agent)} ${step + 1}`,
      scores: steps[step] ?? [],
    })));
  return (
    <div className="overflow-x-auto">
      <table aria-label="Step scores" className="w-full max-w-full border-collapse text-left">
        <thead>
          <tr>
            <th className="py-0.5 pr-2 font-normal text-muted">Step score</th>
            {columns.map((column) => (
              <th key={column.key} className="whitespace-nowrap py-0.5 pr-2 font-normal text-muted">{column.label}</th>
            ))}
          </tr>
        </thead>
        <tbody className="font-mono text-[11px]">
          {dims.map((name) => (
            <tr key={name}>
              <th className="break-all py-0.5 pr-2 font-normal">{name}</th>
              {columns.map((column) => {
                const found = column.scores.find((score) => score.dimension === name);
                return <td key={column.key} className="whitespace-nowrap py-0.5 pr-2">{found ? found.value.toFixed(2) : "—"}</td>;
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** Optional CLI and model suffix for a team seat. */
function seatModel(seat: RoundTrial["seats"][number]): string {
  const parts = [seat.cli, seat.model].filter(Boolean);
  return parts.length > 0 ? ` (${parts.join(" · ")})` : "";
}

/** What an agent of the team's trial did, and whether it saved its run. */
function seatWords({ exit, trajectory }: RoundTrial["seats"][number]): string {
  if (exit === "not_started") return "did not start";
  let ran = "ran";
  if (exit === null) ran = "ran, still running at the end";
  else if (exit !== 0) ran = `ran, exit ${exit}`;
  return `${ran}, ${trajectory ? "saved its run" : "saved no run"}`;
}

/** Format one criterion's dimension, name, optional score and weight. */
function criterionWords(item: NonNullable<RoundTrial["criteria"]>[number]): string {
  const head = `${item.dimension} · ${item.name}`;
  if (item.value === null && item.weight === null) return head;
  const score = item.value === null ? "—" : item.value.toFixed(2);
  const weight = item.weight === null ? "" : ` (weight ${item.weight})`;
  return `${head}: ${score}${weight}`;
}

/** The team's one trial run: how it ended, its model, time and reported cost, seats, and criteria. */
function TeamRun({ trial }: { trial: RoundTrial | undefined }) {
  if (!trial) return <Step name="Team run">Not run</Step>;
  const seats = trial.seats;
  const criteria = trial.criteria ?? [];
  const ran = seats.filter((seat) => seat.exit !== "not_started").length;
  const line = [
    trial.status === "scored" ? "" : ended(trial),
    trial.scores.length === 0 && trial.status !== "no_score" ? "no score" : "",
    trial.model || "",
    trial.seconds === null ? "" : formatSeconds(trial.seconds),
    trial.cost === null ? "" : `cost ${formatUsd(trial.cost)}`,
    seats.length > 0 ? `${ran} of ${seats.length} agents ran` : "",
  ].filter(Boolean);
  return (
    <>
      <Step name="Team run">
        <p>{line.join(" · ") || ended(trial)}</p>
        <ul>
          {seats.map((seat) => (
            <li key={seat.seat} className="break-words">{`${seat.seat}${seatModel(seat)}: ${seatWords(seat)}`}</li>
          ))}
        </ul>
      </Step>
      {criteria.length > 0 ? (
        <Step name="Criteria">
          <ul className="space-y-0.5 font-mono text-[11px]">
            {criteria.map((item, at) => (
              // Two criteria can share a dimension and name across grader outputs.
              <li key={`${at} ${item.dimension} ${item.name}`} className="break-words">{criterionWords(item)}</li>
            ))}
          </ul>
        </Step>
      ) : null}
    </>
  );
}
