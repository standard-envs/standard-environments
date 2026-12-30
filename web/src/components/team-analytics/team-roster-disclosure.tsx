"use client";

import { ChevronDown, ChevronRight } from "lucide-react";
import { useId, useRef, useState } from "react";
import { Chip } from "@/components/ui/chip";
import { seatEffortLabel } from "@/lib/effort-label";
import type { CompetitorRow, Seat } from "@/lib/leaderboard-facets";
import { displayModelName } from "@/lib/self-hosted";

type Team = NonNullable<CompetitorRow["team"]>;

/** Keep a supplied observed effort distinct from a different planned effort. */
function reasoningLabel(seat: Seat) {
  const effort = seat.effective_reasoning ?? seatEffortLabel(seat.cli ?? null, seat.reasoning);
  return seat.reasoning && seat.effective_reasoning && seat.reasoning !== seat.effective_reasoning
    ? `${effort} (planned ${seat.reasoning})` : effort || "—";
}

/** Show a stable lineup label and an accessible full roster without another data read. */
export function TeamRosterDisclosure({ team }: { team: Team }) {
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const id = useId();
  const label = team.label || "Team";
  const drifted = team.seats.some((seat) => seat.drifted);
  const Chevron = open ? ChevronDown : ChevronRight;
  return <div className="space-y-1">
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
      <span className="break-words font-semibold">{label}</span>
      <button type="button" ref={button} aria-expanded={open} aria-controls={id}
        aria-label={`${team.seats.length} ${team.seats.length === 1 ? "member" : "members"} in ${label}`}
        className="inline-flex items-center gap-1 rounded border border-border px-2 py-1 text-accent focus-visible:outline-2 focus-visible:outline-accent"
        onClick={() => setOpen(!open)}>
        <Chevron size={13} aria-hidden />{team.seats.length} {team.seats.length === 1 ? "member" : "members"}
      </button>
      {team.launcher === "package" && <Chip tone="ok">Package</Chip>}
      {drifted && <Chip tone="warn">Drift observed</Chip>}
    </div>
    <div id={id} hidden={!open} className="max-h-64 max-w-[min(44rem,80vw)] overflow-auto rounded border border-border-soft"
      onKeyDown={(event) => {
        if (event.key !== "Escape") return;
        event.stopPropagation();
        setOpen(false);
        button.current?.focus();
      }}>
      {open && <table aria-label={`${label} roster`} tabIndex={0} className="w-full text-left text-xs [&_td]:p-2 [&_th]:p-2">
        <thead className="sticky top-0 z-10 bg-elev text-muted"><tr>
          <th scope="col">Seat</th><th scope="col">Role</th><th scope="col">Labels</th><th scope="col">Model</th>
          <th scope="col">Reasoning</th><th scope="col">Harness / version</th>
        </tr></thead>
        <tbody>{team.seats.map((seat) => <tr key={seat.name} className="border-t border-border-soft">
          <th scope="row" className="font-medium">{seat.name}{seat.drifted && <> <Chip tone="warn">Drift</Chip></>}</th>
          <td>{seat.role || "—"}</td>
          <td>{Object.entries(seat.labels ?? {}).map(([key, value]) => <div key={key}>{key}: {value}</div>)}
            {!Object.keys(seat.labels ?? {}).length && "—"}</td>
          <td>{displayModelName(seat.model) || "—"}</td><td>{reasoningLabel(seat)}</td>
          <td>{[seat.cli, seat.harness_version].filter(Boolean).join(" / ") || "—"}</td>
        </tr>)}</tbody>
      </table>}
    </div>
  </div>;
}
