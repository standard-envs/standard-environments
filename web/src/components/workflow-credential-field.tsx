"use client";

import { useQuery } from "@tanstack/react-query";

import {
  appCli,
  fetchRefinementCredentials,
  picksFor,
  refinementKeys,
  type CredentialChoice,
  type PluginPick,
  type RefinementCredentials,
} from "@/data/refinement-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

const ROLES = [["planner", "Planner"], ["builder", "Builder"]] as const;

type CliCredentials = RefinementCredentials["clis"][number];

/** A saved choice or pick by its name, with why it runs nothing. */
export function choiceName(choice: Pick<CredentialChoice, "credential" | "problem">): string {
  if (!choice.credential) return "A removed sign-in or key";
  if (choice.problem === "choice_removed") return `${choice.credential.label} (removed)`;
  return choice.problem ? `${choice.credential.label} (can't be used)` : choice.credential.label;
}

/** What one role really runs on for a CLI, in ADR-0092 decision 16 order, with whether it blocks starts. */
function roleCredential(
  choice: CredentialChoice | undefined,
  pick: PluginPick | undefined,
  offered: CliCredentials,
  cliName: string,
  workflowName: string,
): { text: string; problem: boolean } {
  const shown = choice ?? pick;
  if (shown) {
    const label = choiceName(shown);
    const source = choice ? (choice.lane ? `saved for ${choice.lane}` : `saved for ${workflowName}`) : "Settings, Plugins";
    if (shown.problem) {
      const why = shown.problem === "choice_removed" ? "was removed" : `has expired or can't run ${cliName}`;
      return { text: `${label} (${source}) ${why}`, problem: true };
    }
    return { text: `${label} (${source})`, problem: false };
  }
  const fallback = offered.credentials.find((each) => each.credential_id === offered.default_id);
  if (!offered.credentials.length) return { text: `no sign-in or key for ${cliName}`, problem: true };
  if (offered.default_problem === "credential_ambiguous") {
    return { text: `more than one sign-in or key for ${cliName}, none set as default`, problem: true };
  }
  if (offered.default_problem) return { text: `your default can't run ${cliName}`, problem: true };
  return { text: fallback ? `${fallback.label} (default)` : "your default", problem: false };
}

/** One-line summary of the credential really used for *serviceCli* at *lane*, or null when none can be read. */
export function credentialSummary(
  read: RefinementCredentials | undefined,
  { serviceCli, cliName, lane, workflowName }: { serviceCli: string; cliName: string; lane: string; workflowName: string },
): { text: string; problem: boolean } | null {
  const cli = appCli(serviceCli);
  if (!read || cli === undefined) return null;
  const offered = read.clis.find((each) => each.cli === cli);
  if (!offered) return null;
  const choices = read.choices.filter((choice) => choice.cli === cli);
  const byRole = ROLES.map(([role, label]) => {
    const mine = choices.filter((choice) => choice.role === role);
    const saved = mine.find((choice) => choice.lane === lane) ?? mine.find((choice) => choice.lane === "");
    const pick = picksFor(read, "workflow-refinement", role).find((each) => each.agent.cli === cli);
    return { label, ...roleCredential(saved, pick, offered, cliName, workflowName) };
  });
  const problem = byRole.some((each) => each.problem);
  if (byRole[0].text === byRole[1].text) {
    return { text: `Using ${byRole[0].text}.`, problem };
  }
  return { text: `${byRole[0].label}: ${byRole[0].text} · ${byRole[1].label}: ${byRole[1].text}.`, problem };
}

/** What the owner's roles can sign in with and run on at one level, read again when any part of it changes. */
export function useRefinementCredentials(userId: string, workflowId: string, lane: string | undefined, enabled: boolean) {
  const read = useQuery({
    queryKey: [...refinementKeys.credentials(userId, workflowId), lane ?? ""],
    queryFn: ({ signal }) => fetchRefinementCredentials(workflowId, lane, signal),
    enabled,
  });
  // A choice saved in another tab is announced for the workflow, not as a credential. A pick is announced by
  // neither: the page follows it (`useFollowPlugins`).
  useLiveSubjects(
    [enabled && liveSubject.credentials(userId), enabled && liveSubject.refinement(workflowId)],
    refinementKeys.credentials(userId, workflowId),
  );
  return read;
}
