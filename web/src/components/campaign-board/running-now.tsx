import Link from "next/link";
import { useMemo } from "react";

import type { CampaignTask } from "@/data/campaigns-client";

import { ContributorMark } from "./campaign-setup";
import { tileHref } from "./task-grid";

/** One contributor and the tasks they are running now. */
interface RunningMember {
  readonly ref: string;
  readonly label: string | null;
  readonly tiles: readonly CampaignTask[];
}

/** Running tiles grouped by who runs them, in benchmark order of their first task. */
function runningByMember(tiles: readonly CampaignTask[]): readonly RunningMember[] {
  const members = new Map<string, { ref: string; label: string | null; tiles: CampaignTask[] }>();
  for (const tile of tiles) {
    if (tile.state !== "running" || !tile.contributorRef) continue;
    const member = members.get(tile.contributorRef);
    if (member === undefined) {
      members.set(tile.contributorRef, { ref: tile.contributorRef, label: tile.contributorLabel, tiles: [tile] });
      continue;
    }
    member.label ??= tile.contributorLabel;
    member.tiles.push(tile);
  }
  return [...members.values()];
}

/** Who is up: each contributor's running tasks, each opening its live run, as Runs' In progress does. */
export function CampaignRunningNow({ tiles, viewerRef }: { tiles: readonly CampaignTask[]; viewerRef: string | null }) {
  const members = useMemo(() => runningByMember(tiles), [tiles]);
  return (
    <section aria-label="Running now" className="rounded-lg border border-border-soft bg-panel p-4">
      <h2 className="section-label mb-2">Running now</h2>
      {members.length === 0 ? (
        <p className="font-mono text-[11.5px] text-faint">Nothing is running right now.</p>
      ) : (
        <ul className="flex flex-col gap-2">
          {members.map((member) => (
            <li key={member.ref} className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1.5 font-mono text-[11px]">
              <span className="flex min-w-[12rem] items-center gap-2">
                <ContributorMark contributorRef={member.ref} label={member.label} />
                <span className="truncate text-text">
                  {member.label ?? "Contributor"}{member.ref === viewerRef ? " (you)" : ""}
                </span>
                <span className="shrink-0 text-faint">{member.tiles.length} running</span>
              </span>
              <span className="flex min-w-0 flex-wrap gap-1.5">
                {member.tiles.map((tile) => {
                  const href = tileHref(tile);
                  const name = tile.taskName;
                  return href ? (
                    <Link
                      key={tile.taskId}
                      href={href}
                      title={`Watch ${name}`}
                      className="max-w-[16rem] truncate rounded border border-accent/40 bg-accent-dim px-1.5 py-0.5 text-accent hover:underline"
                    >
                      {name}
                    </Link>
                  ) : (
                    <span key={tile.taskId} className="max-w-[16rem] truncate rounded border border-border-soft px-1.5 py-0.5 text-muted">
                      {name}
                    </span>
                  );
                })}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
