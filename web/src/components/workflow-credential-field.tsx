"use client";

import { useMutation, useQuery, useQueryClient, type UseQueryResult } from "@tanstack/react-query";
import Link from "next/link";
import { useId } from "react";

import { pluginSettingsHref } from "@/app/(app)/settings/settings-sections";
import { workflowSettingsHref } from "@/app/(app)/tasks/workflows/workflow-addresses";
import { SettingFailure } from "@/components/loop-settings-alert";
import { refusalOf } from "@/components/workflow-refinement";
import { accessErrorStatus, SettingRow, type SettingPlace, type SettingSaver } from "@/components/workflow-setting-field";
import { FieldHelp } from "@/components/ui/field-help";
import {
  appCli,
  fetchRefinementCredentials,
  picksFor,
  refinementKeys,
  roleCredential,
  type AgentPick,
  type CredentialChoice,
  type PluginPick,
  type RefinementCredentials,
  type RefinementSetting,
} from "@/data/refinement-client";
import { credentialLabel } from "@/components/loop-model-combobox";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { keyRefusal, maskRefusedQueryResult, useObserveQueryRefusals } from "@/lib/zero-revocation-gate";

const LABEL = "Sign-in or key";
export const REFINEMENT_ROLES = [["planner", "Planner"], ["builder", "Builder"]] as const;
/** The select's value for a saved choice of which nothing is left. */
const GONE = "gone";

type CliCredentials = RefinementCredentials["clis"][number];

/** Resolve the same lane and workflow choices for the settings rows and the Refine override. */
export function refinementRoles(read: RefinementCredentials | undefined, cli: string, lane?: string) {
  return REFINEMENT_ROLES.map(([role, label]) => ({
    role, label, ...roleCredential(read, "workflow-refinement", role, cli, lane),
  }));
}

/** A saved choice or pick by its name, with why it runs nothing. */
export function choiceName(choice: Pick<CredentialChoice, "credential" | "problem">): string {
  if (!choice.credential) return "A removed sign-in or key";
  if (choice.problem === "choice_removed") return `${choice.credential.label} (removed)`;
  return choice.problem ? `${choice.credential.label} (can't be used)` : choice.credential.label;
}

/** Why the next refinement would not start with what is shown, or null when it would. */
function noticeOf(choice: CredentialChoice | undefined, pick: PluginPick | undefined, offered: CliCredentials, cliName: string): string | null {
  const shown = choice ?? pick;
  if (shown) {
    if (!shown.problem) return null;
    const why = shown.problem === "choice_removed" ? "was removed" : `has expired or can't run ${cliName}`;
    return `${choice ? "This one" : "The one picked under Settings, Plugins"} ${why}. The next refinement won't start until you choose another.`;
  }
  // With none listed there is nothing to choose, whatever the route says of the default.
  if (!offered.credentials.length) return `No sign-in or key for ${cliName}. Add one in Settings.`;
  switch (offered.default_problem) {
    case null:
      return null;
    case "credential_ambiguous":
      return `You have more than one for ${cliName}. Choose one here, or set a default in Settings.`;
    default:
      return `Your default can't run ${cliName} here. Choose one here.`;
  }
}

/** *setting*, on what Settings, Plugins picked where neither the lane nor the workflow saved an agent. The planner
 * and the builder share that one pick, so the builder's stands for both. */
function pickedAgent(setting: RefinementSetting, read: RefinementCredentials | undefined): RefinementSetting {
  const [pick] = setting.inheritedFrom === "default" ? picksFor(read, "workflow-refinement", "builder") : [];
  const cli = pick && setting.choices.find((choice) => appCli(choice.value) === pick.agent.cli);
  return cli ? { ...setting, value: { ...pick.agent, cli: cli.value }, inheritedFrom: "plugins" } : setting;
}

/** What the owner's roles can sign in with and run on at one level, read again when any part of it changes. */
export function useRefinementCredentials(userId: string, workflowId: string, lane: string | undefined, enabled: boolean) {
  useObserveQueryRefusals();
  const client = useQueryClient();
  const queryKey = [...refinementKeys.credentials(userId, workflowId), lane ?? ""];
  const refused = enabled ? keyRefusal(client, queryKey) : undefined;
  const read = useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchRefinementCredentials(workflowId, lane, signal),
    enabled,
    // A successful read lifts a latched refusal even when it repeats cached data.
    notifyOnChangeProps: refused ? "all" : undefined,
  });
  // A choice saved in another tab is announced for the workflow, not as a credential. A pick is announced by
  // neither: the page follows it (`useFollowPlugins`).
  useLiveSubjects(
    [enabled && liveSubject.credentials(userId), enabled && liveSubject.refinement(workflowId)],
    refinementKeys.credentials(userId, workflowId),
  );
  return maskRefusedQueryResult(client, queryKey, read);
}

/** Legacy combined `type: "agent"` setting with its owner's planner and builder credentials under it. */
export function WorkflowAgentRows({ setting, inherited, place, saver }: {
  setting: RefinementSetting;
  inherited?: RefinementSetting;
  place: SettingPlace;
  saver: SettingSaver;
}) {
  const { workflowId, userId, lane, owned } = place;
  const serviceOn = place.serviceOn ?? true;
  const canEdit = place.canEdit ?? (owned && serviceOn);
  const unsaved = setting.inheritedFrom === "default";
  const asked = canEdit && (unsaved || appCli((setting.value as AgentPick).cli) !== undefined);
  const credentials = useRefinementCredentials(userId, workflowId, lane, asked);
  // The pick may put another agent in the row, so it isn't drawn before that is known.
  if (asked && unsaved && !credentials.isFetched) {
    return <p role="status" className="py-2.5 font-mono text-[11px] text-faint">Loading agent…</p>;
  }
  const agent = pickedAgent(setting, canEdit ? credentials.data : undefined);
  const serviceCli = (agent.value as AgentPick).cli;
  const cliName = agent.choices.find((choice) => choice.value === serviceCli)?.label ?? serviceCli;
  return (
    <>
      <SettingRow setting={agent} inherited={inherited} place={place} saver={saver} />
      {asked ? (
        place.credentialMode === "summary" ? (
          <WorkflowCredentialSummary
            serviceCli={serviceCli}
            cliName={cliName}
            credentials={credentials}
            place={place}
          />
        ) : (
          <WorkflowCredentialField
            serviceCli={serviceCli}
            cliName={cliName}
            credentials={credentials}
            place={place}
            saveRole={saver.saveRole}
            usingPluginsAgent={agent.inheritedFrom === "plugins"}
          />
        )
      ) : null}
    </>
  );
}

/** Warning sentence for a saved credential override that was removed or cannot run *cliName*. */
function overrideProblem(choice: CredentialChoice, cliName: string): string | null {
  if (!choice.problem) return null;
  const why = choice.problem === "choice_removed" ? "was removed" : `has expired or can't run ${cliName}`;
  return `This one ${why}. The next refinement won't start until you choose another.`;
}

/** Inline summary of actual saved workflow/lane credential overrides for mounted workflow and lane pages. */
export function WorkflowCredentialSummary({ serviceCli, cliName, credentials, place }: {
  serviceCli: string;
  cliName: string;
  credentials: UseQueryResult<RefinementCredentials>;
  place: SettingPlace;
}) {
  const { workflowId, userId, workflowName, lane } = place;
  const client = useQueryClient();
  const cli = appCli(serviceCli);
  const latched = keyRefusal(client, [...refinementKeys.credentials(userId, workflowId), lane ?? ""]);
  const errStatus = accessErrorStatus(credentials.error) ?? accessErrorStatus(latched);
  const absent = errStatus === 404;
  const denied = errStatus === 401 || errStatus === 403;
  if (cli === undefined || absent) return null;

  const choices = denied ? [] : (credentials.data?.choices.filter((choice) => choice.cli === cli) ?? []);
  const activeRoles = REFINEMENT_ROLES.flatMap(([role, roleLabel]) => {
    const roleChoices = choices.filter((choice) => choice.role === role);
    const own = roleChoices.find((choice) => choice.lane === (lane ?? ""));
    const inherited = lane ? roleChoices.find((choice) => choice.lane === "") : undefined;
    const active = own ?? inherited;
    if (!active) return [];
    const scope: "own" | "workflow" = own ? "own" : "workflow";
    return [{ role, roleLabel, choice: active, scope }];
  });

  if (!denied && !credentials.isError && activeRoles.length === 0) return null;

  const hasOwn = activeRoles.some((each) => each.scope === "own");
  const hasInherited = activeRoles.some((each) => each.scope === "workflow");

  return (
    <div role="group" aria-label={LABEL} className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
      <span className="self-start text-[12px] text-muted">{LABEL}</span>
      <div className="min-w-0 space-y-1.5 text-[12px]">
        {denied ? (
          <SettingFailure text="You don't have access to sign-in or key overrides." />
        ) : credentials.isError ? (
          <SettingFailure text="Could not load your sign-ins and keys." onRetry={() => void credentials.refetch()} />
        ) : null}
        {activeRoles.map(({ role, roleLabel, choice, scope }) => {
          const problem = overrideProblem(choice, cliName);
          return (
            <div key={role} className="space-y-0.5">
              <p className="break-words">
                <span className="font-mono text-[10.5px] text-faint">{roleLabel}</span>{" "}
                {scope === "workflow"
                  ? `Same as ${workflowName}: ${choiceName(choice)}`
                  : choiceName(choice)}
              </p>
              {problem ? <p className="text-[11.5px] text-warn">{problem}</p> : null}
            </div>
          );
        })}
        {activeRoles.length > 0 ? (
          <p className="flex flex-wrap items-center gap-2 text-[11px] text-muted">
            {hasOwn && hasInherited ? (
              <>
                <Link href={workflowSettingsHref(workflowId, lane)} className="underline">
                  Edit or clear in lane settings
                </Link>
                <Link href={workflowSettingsHref(workflowId)} className="underline">
                  Edit or clear in workflow settings
                </Link>
              </>
            ) : hasOwn ? (
              <Link href={workflowSettingsHref(workflowId, lane)} className="underline">
                Edit or clear in Settings
              </Link>
            ) : (
              <Link href={workflowSettingsHref(workflowId)} className="underline">
                Edit or clear in workflow settings
              </Link>
            )}
          </p>
        ) : null}
      </div>
    </div>
  );
}

/** Which of the owner's sign-ins, keys and CLI API proxies the planner and the builder run on, under the agent they run. */
export function WorkflowCredentialField({ serviceCli, cliName, credentials, place, saveRole, usingPluginsAgent = false }: {
  serviceCli: string;
  cliName: string;
  credentials: UseQueryResult<RefinementCredentials>;
  place: SettingPlace;
  /** Whether Settings, Plugins supplied the default agent for this level. */
  usingPluginsAgent?: boolean;
  saveRole: SettingSaver["saveRole"];
}) {
  const { workflowId, userId, lane } = place;
  const client = useQueryClient();
  const cli = appCli(serviceCli);
  // Where refinement is not set up the route is not there, and there is nothing to say.
  const latched = keyRefusal(client, [...refinementKeys.credentials(userId, workflowId), lane ?? ""]);
  const errStatus = accessErrorStatus(credentials.error) ?? accessErrorStatus(latched);
  const absent = errStatus === 404;
  const denied = errStatus === 401 || errStatus === 403;
  if (cli === undefined || absent) return null;
  const offered = denied ? undefined : credentials.data?.clis.find((each) => each.cli === cli);
  if (!offered && !credentials.isError) return null;
  const choices = denied ? [] : (credentials.data?.choices.filter((choice) => choice.cli === cli) ?? []);
  /** What Settings, Plugins picked for *role* on this CLI. */
  const pickOf = (role: string) =>
    denied ? undefined : picksFor(credentials.data, "workflow-refinement", role).find((pick) => pick.agent.cli === cli);
  // With nothing listed, saved or picked there is no select to draw.
  const nothing = offered?.credentials.length === 0 && choices.length === 0 && !REFINEMENT_ROLES.some(([role]) => pickOf(role));

  return (
    <div role="group" aria-label={LABEL} className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
      <div className="flex items-center gap-1.5 self-start text-[12px] text-muted">
        <span>{LABEL}</span>
        <FieldHelp label={LABEL} what="Which of your saved sign-ins, keys or CLI API proxies the planner and the builder run on." />
      </div>
      <div className="min-w-0 space-y-2">
        {/* Planner and Builder share one credential query per workflow or lane. Each role saves separately. */}
        {denied ? (
          <SettingFailure text="You don't have access to sign-in or key overrides." />
        ) : credentials.isError ? (
          <SettingFailure text="Could not load your sign-ins and keys." onRetry={() => void credentials.refetch()} />
        ) : null}
        {offered && nothing ? <p className="text-[11.5px] text-warn">{noticeOf(undefined, undefined, offered, cliName)}</p> : null}
        {offered && !nothing
          ? REFINEMENT_ROLES.map(([role, label]) => (
              <RoleSelect
                // What one CLI's save said is not said about another.
                key={`${cli} ${role}`}
                saveRole={saveRole}
                role={role}
                label={label}
                offered={offered}
                cliName={cliName}
                choices={choices.filter((choice) => choice.role === role)}
                pick={pickOf(role)}
                place={place}
              />
            ))
          : null}
        <p className="text-[11px] text-muted">
          {usingPluginsAgent ? "Agent picked in " : "Keys, sign-ins and proxies are picked in "}
          <Link href={pluginSettingsHref("workflow-refinement")} className="underline">
            Settings, Plugins, Workflow refinement
          </Link>
          .
        </p>
      </div>
    </div>
  );
}

/** One role's select: what it falls back to, each usable credential, and a saved one that can't be used. */
function RoleSelect({ role, label, offered, cliName, choices, pick, place, saveRole }: {
  saveRole: SettingSaver["saveRole"];
  role: string;
  label: string;
  offered: CliCredentials;
  cliName: string;
  /** This role's saved choices for this CLI: the workflow's, and the lane's on a lane. */
  choices: readonly CredentialChoice[];
  /** This role's pick under Settings, Plugins. */
  pick: PluginPick | undefined;
  place: SettingPlace;
}) {
  const { workflowId, userId, workflowName, lane = "" } = place;
  const id = useId();
  const client = useQueryClient();
  const save = useMutation({
    // One select's changes go one after another, so an older pick never lands last.
    scope: { id: `refinement-credential ${workflowId} ${lane} ${role}` },
    mutationKey: refinementKeys.credentials(userId, workflowId),
    mutationFn: (value: string) => {
      const choice = { lane, cli: offered.cli, credential_id: value || null };
      return saveRole(role, choice);
    },
    /** Stays "Saving…" until the choices are read again. */
    onSuccess: () => client.invalidateQueries({ queryKey: refinementKeys.credentials(userId, workflowId) }),
  });
  const own = choices.find((choice) => choice.lane === lane);
  const inherited = lane ? choices.find((choice) => choice.lane === "") : undefined;
  const fallback = offered.credentials.find((each) => each.credential_id === offered.default_id);
  let first = "Your default";
  if (inherited) first = `Same as ${workflowName}: ${choiceName(inherited)}`;
  else if (pick) first = `From Settings, Plugins: ${choiceName(pick)}`;
  else if (fallback) first = `Your default: ${fallback.label}`;
  else if (offered.default_problem === "credential_ambiguous") first = "Your default (none set)";
  const chosen = own ? (own.credential?.credential_id ?? GONE) : "";
  const notice = noticeOf(own ?? inherited, pick, offered, cliName);

  return (
    <div className="space-y-1">
      <label htmlFor={id} className="block font-mono text-[10.5px] text-faint">
        {label}
      </label>
      <select
        id={id}
        className="input max-w-full text-[12px]"
        value={save.isPending ? save.variables : chosen}
        onChange={(event) => save.mutate(event.target.value)}
      >
        <option value="">{first}</option>
        {offered.credentials.map((each) => (
          <option key={each.credential_id} value={each.credential_id}>
            {credentialLabel(each)}
          </option>
        ))}
        {/* A saved one that is no longer usable would otherwise show as another. */}
        {own && !offered.credentials.some((each) => each.credential_id === chosen) ? (
          <option value={chosen} disabled>
            {choiceName(own)}
          </option>
        ) : null}
      </select>
      {notice ? <p className="text-[11.5px] text-warn">{notice}</p> : null}
      {save.isPending ? <p role="status" className="text-[11px] text-muted">Saving…</p> : null}
      {save.isSuccess ? <p role="status" className="text-[11px] text-ok">Saved.</p> : null}
      {save.isError ? <SettingFailure field={label} text={refusalOf(save.error)} /> : null}
    </div>
  );
}
