"use client";

import { useQuery } from "@tanstack/react-query";

import { FileRow, runFolderQueryKey } from "@/components/run-folder";
import { TrialTeamMembers } from "@/components/trial-team-members";
import type { fetchApiTrial } from "@/data/client";
import { fetchAllTrialFiles, type RunFolderPhase } from "@/data/trial-stream";
import type { SeatScore } from "@/lib/zero-seat-scores";

type TeamMember = Awaited<ReturnType<typeof fetchApiTrial>>["team_members"][number];

/** A run-folder path's label as one of *seat*'s logs, else null; its transcript is listed under Traces.
 *  Only the folder's own files: the folders below it hold the CLI's session stores. */
function seatLog(path: string, seat: string): string | null {
  const [name, folder, agent, step, steps] = path.split("/").reverse();
  if (folder !== seat || agent !== "agent" || name === "trajectory.json") return null;
  return steps === "steps" ? `${step}/${name}` : name;
}

/** A team trial's seats, and its failed seats' logs from the run folder, only for a
 *  viewer who may read it (its submitter, or an admin). */
// Review (PR 4823, JEf2-), shown invalid: raw hub messages.json UI was removed by STA-1624; the file stays in Run folder.
export function TrialTeam({ trialId, devUserId, members, scores, errors, canReadFolder, phase }: {
  trialId: string;
  devUserId: string;
  members: readonly TeamMember[];
  scores?: ReadonlyMap<string, SeatScore>;
  errors: Readonly<Record<string, string>>;
  canReadFolder: boolean;
  phase?: RunFolderPhase;
}) {
  // Review (PR 4823, JEf3B), shown invalid: only failed seats show logs here, so healthy teams skip listing the folder;
  // RunFolder below still reports an unavailable agent phase folder when opened.
  const listing = useQuery({
    queryKey: runFolderQueryKey(trialId, devUserId, null, phase),
    queryFn: () => fetchAllTrialFiles(trialId, phase),
    enabled: canReadFolder && members.some((member) => member.lifecycle_status === "errored"),
  });
  // A disabled query keeps its last answer, so it is used only while the viewer may read the folder.
  const listed = canReadFolder ? listing.data : undefined;
  // A 404 on a phase folder is a tree missing from storage, said as the run folder section says it.
  const missing = phase && listed?.unavailable;
  const files = listed?.files ?? [];
  /** The log rows of one seat, or null when the folder holds none. */
  const logs = (seat: string) => {
    const found = files.flatMap((file) => {
      const label = seatLog(file.path, seat);
      return label === null ? [] : [{ file, label }];
    });
    return found.length === 0 ? null : (
      <div role="group" aria-label={`${seat} logs`}>
        {found.map(({ file, label }) => (
          <FileRow key={file.path} trialId={trialId} devUserId={devUserId} file={file} label={label} indent={0} phase={phase} />
        ))}
      </div>
    );
  };
  return (
    <>
      <TrialTeamMembers members={members} scores={scores} errors={errors} logs={logs} />
      {listing.error ? (
        <p role="alert" className="px-3 pb-3 font-mono text-[11px] text-err">
          Failed to read the team&apos;s files: {listing.error.message}
        </p>
      ) : null}
      {missing ? (
        <p role="alert" className="px-3 pb-3 font-mono text-[11px] text-warn">
          This trial&apos;s {phase} phase folder is unavailable in storage.
        </p>
      ) : null}
      {listed?.truncated ? (
        <p className="px-3 pb-3 font-mono text-[10.5px] text-warn">Not every file in the run folder is listed.</p>
      ) : null}
    </>
  );
}
