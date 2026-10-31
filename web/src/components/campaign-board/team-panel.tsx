import { useMemo } from "react";

import type { CampaignTask } from "@/data/campaigns-client";
import { cn } from "@/lib/utils";

/** One contributor's share of the work. */
interface TeamMember {
  readonly ref: string;
  readonly label: string;
  readonly held: number;
  readonly finished: number;
}

/** Everyone on the board in benchmark order, so nothing here reads as a ranking. */
export function teamOf(tiles: readonly CampaignTask[]): readonly TeamMember[] {
  const team = new Map<string, TeamMember>();
  for (const tile of tiles) {
    if (!tile.contributorRef) continue;
    const member = team.get(tile.contributorRef);
    team.set(tile.contributorRef, {
      ref: tile.contributorRef,
      label: member?.label ?? tile.contributorLabel ?? "Contributor",
      held: (member?.held ?? 0) + 1,
      finished: (member?.finished ?? 0) + (tile.state === "finished" ? 1 : 0),
    });
  }
  return [...team.values()];
}

/** Who is working on this campaign: a team, so no member is ranked against another. */
export function CampaignTeamPanel({
  tiles,
  viewerRef,
}: {
  tiles: readonly CampaignTask[];
  viewerRef: string | null;
}) {
  const team = useMemo(() => teamOf(tiles), [tiles]);
  return (
    <section aria-label="Team" className="rounded-lg border border-border-soft bg-panel p-4">
      <h2 className="section-label mb-2">Team</h2>
      {team.length === 0 ? (
        <p className="font-mono text-[11.5px] text-faint">Nobody holds a task right now.</p>
      ) : (
        <ul className="flex flex-col gap-2">
          {team.map((member) => (
            <li key={member.ref} className="font-mono text-[11px]">
              <div className="flex items-baseline justify-between gap-3">
                <span className={cn("min-w-0 truncate", member.ref === viewerRef ? "text-text" : "text-muted")}>
                  {member.label}{member.ref === viewerRef ? " (you)" : ""}
                </span>
                <span className="shrink-0 text-faint">{member.finished} of {member.held} finished</span>
              </div>
              <div className="mt-1 h-1 rounded-full bg-elev">
                <div
                  className="h-full rounded-full bg-ok"
                  style={{ width: `${(member.finished / member.held) * 100}%` }}
                />
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
