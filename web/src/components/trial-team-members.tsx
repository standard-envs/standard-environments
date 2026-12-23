import { Fragment } from "react";

import { Chip, type ChipProps } from "@/components/ui/chip";
import type { fetchApiTrial } from "@/data/client";
import { seatEffortLabel } from "@/lib/effort-label";
import { seatCostLabel } from "@/lib/retained-metrics";
import { displayModelName } from "@/lib/self-hosted";

type TeamMember = Awaited<ReturnType<typeof fetchApiTrial>>["team_members"][number];

/** The states that are good or bad news; every other state stays neutral. */
const STATE_TONES: Readonly<Record<string, ChipProps["tone"]>> = {
  completed: "ok",
  startup_failed: "err",
  errored: "err",
  timed_out: "warn",
};

/** What the seat ran, or what its lineup planned when nothing was observed; a line breaks only between parts. */
function SeatRuntime({ member }: { member: TeamMember }) {
  const parts = [
    member.observed_cli ?? member.planned_cli,
    displayModelName(member.observed_model ?? member.planned_model),
    seatEffortLabel(member.planned_cli, member.planned_reasoning),
  ].filter(Boolean);
  if (parts.length === 0) return "—";
  return parts.map((part, index) => (
    <Fragment key={index}>{index > 0 ? " · " : null}<span className="whitespace-nowrap">{part}</span></Fragment>
  ));
}

/** A recorded count, with an unrecorded one kept apart from zero. */
function count(value: number | null): string {
  return value === null ? "—" : value.toLocaleString("en-US");
}

/** One row per seat of a team trial: what it ran, how it ended, and what it received and used. */
export function TrialTeamMembers({ members }: { members: readonly TeamMember[] }) {
  if (members.length === 0) return null;
  const seats = [...members].sort((a, b) => a.seat_name.localeCompare(b.seat_name, "en", { numeric: true }));
  return (
    <section aria-label="Team" className="border-t border-border">
      <h3 className="section-label px-3 py-2.5">team</h3>
      <div className="overflow-x-auto px-3 pb-3">
        <table className="w-full text-left text-xs [&_td]:pr-2 [&_th]:pr-2 [&_th]:py-1 [&_th]:align-bottom">
          <thead><tr className="text-muted">
            <th>Seat</th><th>Harness and model</th><th>State</th><th>Assigned</th><th>Messages received</th>
            <th>Steps</th><th>Input</th><th>Cached</th><th>Output</th><th>Cost</th>
          </tr></thead>
          <tbody>{seats.map((member) => (
            <tr key={member.seat_name} className="border-t border-border-soft align-baseline">
              <td className="py-1.5 font-mono">
                {member.seat_name}
                {member.role ? <span className="ml-1.5 text-muted">{member.role}</span> : null}
              </td>
              <td className="font-mono"><SeatRuntime member={member} /></td>
              <td>
                <Chip tone={STATE_TONES[member.lifecycle_status] ?? "neutral"}>{member.lifecycle_status}</Chip>
                {member.startup_error ? (
                  <p className="mt-1 max-w-80 whitespace-pre-wrap break-words text-err">{member.startup_error}</p>
                ) : null}
              </td>
              <td>{member.assigned === null ? "—" : member.assigned ? "yes" : "no"}</td>
              <td className="font-mono">{count(member.assignment_count)}</td>
              <td className="font-mono">{count(member.n_steps)}</td>
              <td className="font-mono">{count(member.n_input_tokens)}</td>
              <td className="font-mono">{count(member.n_cache_tokens)}</td>
              <td className="font-mono">{count(member.n_output_tokens)}</td>
              <td className="font-mono text-cost">{seatCostLabel(member.cost_usd, member.unpriced_requests)}</td>
            </tr>
          ))}</tbody>
        </table>
      </div>
    </section>
  );
}
