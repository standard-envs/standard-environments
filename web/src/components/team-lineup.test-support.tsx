import { type ReactNode } from "react";

import { JudgeControls, useJudgeSetup } from "./run-setup";
import { TeamLineup, TeamNames, TeamReadError, useTeamLineup, type LineupTask, type TeamLaunch } from "./team-lineup";

/** The team part as a launcher mounts it: its sections, and one button that submits what they hold. */
export function LineupHost({ tasks, user, start, children }: {
  tasks: readonly LineupTask[]; user: string; start: (launches: TeamLaunch[]) => void; children?: ReactNode;
}) {
  const lineup = useTeamLineup({ user, tasks, judge: useJudgeSetup(user) });
  const { judge } = lineup;
  if (!lineup.teams.length && !lineup.unread.size) return <><TeamReadError lineup={lineup} />{children}</>;
  return <>
    <TeamLineup lineup={lineup} user={user} endpoints={judge.endpoints} />
    <TeamNames lineup={lineup} />
    <JudgeControls {...judge} {...lineup.judgeDefaults}
      onPickJudgeBackend={judge.pickJudgeBackend} onPickJudgeCredential={judge.setJudgeCredentialId}
      onPickJudgeModel={judge.pickJudgeModel} onPickJudgeEffort={judge.setJudgeEffort}
      onRetryJudgeCatalog={judge.retryJudgeCatalog} onRetryJudgeCredentials={judge.retryJudgeCredentials} />
    {lineup.refusal && <p>{lineup.refusal}</p>}
    <button disabled={Boolean(lineup.refusal)} onClick={() => start(lineup.launches())}>Run</button>
  </>;
}
