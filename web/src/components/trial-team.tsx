"use client";

import { useQueries, useQuery } from "@tanstack/react-query";

import { FilePreview, FileRow, runFolderQueryKey } from "@/components/run-folder";
import { TrialTeamMembers } from "@/components/trial-team-members";
import type { fetchApiTrial } from "@/data/client";
import { fetchAllTrialFiles, fetchTrialFile, fetchTrialFiles, type RunFolderPhase } from "@/data/trial-stream";
import { readTeamMessages } from "@/lib/team-run";

type TeamMember = Awaited<ReturnType<typeof fetchApiTrial>>["team_members"][number];

/** A run-folder path's label as one of *seat*'s logs, else null; its transcript is listed under Traces.
 *  Only the folder's own files: the folders below it hold the CLI's session stores. */
function seatLog(path: string, seat: string): string | null {
  const [name, folder, agent, step, steps] = path.split("/").reverse();
  if (folder !== seat || agent !== "agent" || name === "trajectory.json") return null;
  return steps === "steps" ? `${step}/${name}` : name;
}

/** Whether a run-folder path is a hub's saved messages. */
const isHubMessages = (path: string) => /(^|\/)agent\/hub\/messages\.json$/.test(path);

/** The hub's message files, listing the trial's hub folder and each step's one directory at a time,
 *  and whether any of those listings answered 404. */
async function fetchHubMessagePaths(trialId: string, phase?: RunFolderPhase) {
  let unavailable = false;
  /** One directory of this trial's run folder. */
  const list = async (directory: string) => {
    const listing = await fetchTrialFiles(trialId, directory, phase);
    unavailable ||= listing.unavailable === true;
    return listing;
  };
  const folders = await Promise.all((await list("")).directories.map(
    async (trial) => [trial, ...(await list(`${trial}/steps`)).directories]));
  const hubs = await Promise.all(folders.flat().map((folder) => list(`${folder}/agent/hub`)));
  return { paths: hubs.flatMap((hub) => hub.files.map((file) => file.path)).filter(isHubMessages), unavailable };
}

/** A team trial's seats, their failed seats' logs and its messages, from the run folder
 *  only for a viewer who may read it (its submitter, or an admin). */
export function TrialTeam({ trialId, devUserId, members, errors, canReadFolder, phase }: {
  trialId: string;
  devUserId: string;
  members: readonly TeamMember[];
  errors: Readonly<Record<string, string>>;
  canReadFolder: boolean;
  phase?: RunFolderPhase;
}) {
  // Every team run asks, errored seat or not: Messages finds the hub's files in this listing.
  const listing = useQuery({
    queryKey: runFolderQueryKey(trialId, devUserId, null, phase),
    queryFn: () => fetchAllTrialFiles(trialId, phase),
    enabled: canReadFolder && members.length > 0,
  });
  // A disabled query keeps its last answer, so both are used only while the viewer may read the folder.
  const listed = canReadFolder ? listing.data : undefined;
  // A cut listing can end before the hub's folder, so the hub folders are then listed by themselves.
  const cut = listed?.truncated === true;
  const hub = useQuery({
    queryKey: [...runFolderQueryKey(trialId, devUserId, null, phase), "hub"],
    queryFn: () => fetchHubMessagePaths(trialId, phase),
    enabled: cut,
  });
  const hubRead = cut ? hub.data : undefined;
  // A 404 on a phase folder is a tree missing from storage, said as the run folder section says it.
  const missing = phase && (listed?.unavailable || hubRead?.unavailable);
  const failure = listing.error ?? hub.error;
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
      <TrialTeamMembers members={members} errors={errors} logs={logs} />
      {failure ? (
        <p role="alert" className="px-3 pb-3 font-mono text-[11px] text-err">
          Failed to read the team&apos;s files: {failure.message}
        </p>
      ) : null}
      {missing ? (
        <p role="alert" className="px-3 pb-3 font-mono text-[11px] text-warn">
          This trial&apos;s {phase} phase folder is unavailable in storage.
        </p>
      ) : null}
      {cut ? (
        <p className="px-3 pb-3 font-mono text-[10.5px] text-warn">Not every file in the run folder is listed.</p>
      ) : null}
      <TeamMessages
        trialId={trialId}
        devUserId={devUserId}
        phase={phase}
        paths={cut ? hubRead?.paths ?? [] : files.map((file) => file.path).filter(isHubMessages)}
      />
    </>
  );
}

/** The messages the team's hub saved, in number order; nothing when it saved no file. */
function TeamMessages({ trialId, devUserId, phase, paths }: {
  trialId: string;
  devUserId: string;
  phase?: RunFolderPhase;
  paths: readonly string[];
}) {
  // Review finding shown invalid: one read per file, and the hub writes one file per step.
  // No bound: CLAUDE.md Code rule 12 asks for a measured incident before a cap, and there is none.
  const files = useQueries({
    queries: paths.map((path) => ({
      queryKey: [...runFolderQueryKey(trialId, devUserId, null, phase), path],
      queryFn: () => fetchTrialFile(trialId, path, phase),
    })),
  });
  const failed = files.find((file) => file.error);
  // A file past the content route's size arrives cut and will not parse, so it is shown as it is.
  const cut = files.some((file) => file.data?.truncated);
  const messages = cut ? [] : readTeamMessages(files.map((file) => file.data?.text ?? ""));
  if (!failed && !cut && messages.length === 0) return null;
  return (
    <section aria-label="Messages" className="border-t border-border">
      <h3 className="section-label px-3 py-2.5">messages</h3>
      {failed ? (
        <p role="alert" className="px-3 pb-3 font-mono text-[11px] text-err">
          Failed to read the messages: {failed.error?.message}
        </p>
      ) : null}
      {cut ? paths.map((path) => (
        <FilePreview key={path} trialId={trialId} devUserId={devUserId} path={path} phase={phase} />
      )) : (
        <ol className="px-3 pb-3 text-xs">
          {messages.map((message, index) => (
            <li key={message.n ?? `unnumbered-${index}`} className="border-t border-border-soft py-1.5">
              <p className="font-mono text-muted">
                <time dateTime={message.utc} title={message.utc}>{message.utc.slice(11, 19)}</time>
                {` ${message.from} → ${message.to}`}
              </p>
              <p className="mt-0.5 whitespace-pre-wrap break-words">{message.text}</p>
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
