import Link from "next/link";
import { useMemo } from "react";

import type { CampaignTask } from "@/data/campaigns-client";

import { tileHref } from "./task-grid";

/** How many finished tasks the feed shows; the grid holds all of them. */
const FEED_ROWS = 20;

/** The newest finished tasks, with who ran each one. */
export function CampaignLiveFeed({ tiles }: { tiles: readonly CampaignTask[] }) {
  const newest = useMemo(
    () =>
      tiles
        .filter((tile) => tile.state === "finished" && tile.finishedAt !== null)
        .sort((a, b) => (b.finishedAt ?? 0) - (a.finishedAt ?? 0))
        .slice(0, FEED_ROWS),
    [tiles],
  );
  return (
    <section aria-label="Live feed" className="rounded-lg border border-border-soft bg-panel p-4">
      <h2 className="section-label mb-2">Latest</h2>
      {newest.length === 0 ? (
        <p className="font-mono text-[11.5px] text-faint">Finished tasks land here.</p>
      ) : (
        <ol className="flex flex-col gap-1">
          {newest.map((tile) => (
            <li key={tile.taskId} className="flex items-baseline justify-between gap-3 font-mono text-[11px]">
              <Link href={tileHref(tile) ?? "#"} className="min-w-0 truncate text-muted hover:text-text">
                {tile.taskName}
              </Link>
              <span className="shrink-0 text-faint">
                {tile.contributorLabel ?? "Contributor"} · {tile.machineResultRole === "execution_integrity" ? "Execution integrity: " : ""}{tile.reward?.toFixed(2) ?? "—"}
              </span>
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
