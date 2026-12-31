import { Fragment, type ReactNode } from "react";

import { Chip, type ChipProps } from "@/components/ui/chip";
import type { fetchApiTrial } from "@/data/client";
import { seatEffortLabel } from "@/lib/effort-label";
import { seatCostLabel } from "@/lib/retained-metrics";
import { displayModelName } from "@/lib/self-hosted";
import type { SeatScore } from "@/lib/zero-seat-scores";

type TeamMember = Awaited<ReturnType<typeof fetchApiTrial>>["team_members"][number];

/** The states that are good or bad news; every other state stays neutral. */
const STATE_TONES: Readonly<Record<string, ChipProps["tone"]>> = {
  completed: "ok",
  startup_failed: "err",
  errored: "err",
  timed_out: "warn",
};

/** What the seat ran, or what its lineup planned when nothing was observed; a line breaks only between parts.
 *  An effort it did not run at as planned names both. */
function SeatRuntime({ member }: { member: TeamMember }) {
  const { planned_reasoning: planned, observed_reasoning: ran } = member;
  // Review finding (use the CLI it ran as) shown invalid: only a planned seat can be said to
  // have been given no level, and an import has a CLI it ran as but no plan.
  const effort = seatEffortLabel(member.planned_cli, ran ?? planned);
  // Review finding (the planned effort is a caption) shown invalid: it is the seat's own
  // stored value, as its harness and model are, and no remark on a figure.
  const parts = [
    member.observed_cli ?? member.planned_cli,
    displayModelName(member.observed_model ?? member.planned_model),
    ran && planned && ran !== planned ? `${effort} (planned ${planned})` : effort,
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

/** "Not used" for a seat that did no work, else its own score, else a dash, called ungraded only once a stored part
 *  lists the seat: before the first answer, or while its parts are withheld, nothing says so. */
function seatVerdict(seat: SeatScore | undefined) {
  if (seat?.notUsed) return <Chip tone="neutral">not used</Chip>;
  if (seat?.score !== undefined) return <span className="font-mono">{seat.score.toFixed(2)}</span>;
  return <span role="img" aria-label={seat ? "Ungraded" : "Unavailable"} className="text-muted">—</span>;
}

/** What a seat shows as its score, with a mark when the grader disagrees with the run. */
function SeatScoreValue({ seat }: { seat: SeatScore | undefined }) {
  return (
    <span className="inline-flex items-center gap-1.5">
      {seatVerdict(seat)}
      {seat?.conflict ? <Chip tone="warn">conflict</Chip> : null}
    </span>
  );
}

/** One row per seat of a team trial: what it ran, how it ended, its score from *scores*, and what it received and used.
 *  A failed seat also shows its recorded error from *errors*, and its *logs* under its row. */
export function TrialTeamMembers({ members, scores, errors = {}, logs }: {
  members: readonly TeamMember[];
  scores?: ReadonlyMap<string, SeatScore>;
  errors?: Readonly<Record<string, string>>;
  logs?: (seat: string) => ReactNode;
}) {
  if (members.length === 0) return null;
  const seats = [...members].sort((a, b) => a.seat_name.localeCompare(b.seat_name, "en", { numeric: true }));
  return (
    <section aria-label="Team" className="border-t border-border">
      <h3 className="section-label px-3 py-2.5">team</h3>
      <div className="overflow-x-auto px-3 pb-3 [container-type:inline-size]">
        <table className="w-full text-left text-xs [&_td]:pr-2 [&_th]:pr-2 [&_th]:py-1 [&_th]:align-bottom">
          <thead><tr className="text-muted">
            <th>Seat</th><th>Harness and model</th><th>State</th><th>Score</th><th>Assigned</th><th>Messages received</th>
            <th>Steps</th><th>Input</th><th>Cached</th><th>Output</th><th>Cost</th>
          </tr></thead>
          <tbody>{seats.map((member) => {
            const kept = member.lifecycle_status === "errored" ? logs?.(member.seat_name) : null;
            return (
            <Fragment key={member.seat_name}>
            <tr className="border-t border-border-soft align-baseline">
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
                {errors[member.seat_name] ? (
                  <p className="mt-1 max-w-80 break-words font-mono text-err">{errors[member.seat_name]}</p>
                ) : null}
              </td>
              <td><SeatScoreValue seat={scores?.get(member.seat_name)} /></td>
              <td>{member.assigned === null ? "—" : member.assigned ? "yes" : "no"}</td>
              <td className="font-mono">{count(member.assignment_count)}</td>
              <td className="font-mono">{count(member.n_steps)}</td>
              <td className="font-mono">{count(member.n_input_tokens)}</td>
              <td className="font-mono">{count(member.n_cache_tokens)}</td>
              <td className="font-mono">{count(member.n_output_tokens)}</td>
              <td className="font-mono text-cost">{seatCostLabel(member.cost_usd, member.unpriced_requests)}</td>
            </tr>
            {kept ? <tr><td colSpan={11}><div className="sticky left-0 w-[100cqw]">{kept}</div></td></tr> : null}
            </Fragment>
            );
          })}</tbody>
        </table>
      </div>
    </section>
  );
}
