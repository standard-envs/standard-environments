"use client";

import { useId } from "react";

import { HarnessSelect } from "@/components/workflow-agent-field";
import { choiceName } from "@/components/workflow-credential-field";
import { credentialLabel, LoopModelCombobox } from "@/components/loop-model-combobox";
import { roleCredential, type CredentialChoice, type RefinementCredentials, type RefinementSetting } from "@/data/refinement-client";

/** Shared container-width grid template for the Agents column header and every role row. */
export const ROLE_ROW_GRID = "@[52rem]:grid-cols-[5.5rem_9.5rem_minmax(0,1fr)_minmax(10rem,13rem)] @[52rem]:gap-2.5";
/** Shared container-width split for Model and Effort inside the Model + Effort cell. */
export const MODEL_EFFORT_GRID = "@[22rem]:grid-cols-[minmax(13rem,1fr)_8.5rem]";

/** One role's CLI and model as the form holds them; `model` is null until one is picked. */
export interface RoleAgent {
  readonly cli: string;
  readonly model: string | null;
  readonly effort: string;
  /** A credential picked with this model, separate from a manual role choice. */
  readonly credentialId?: string;
}

/** What one role can sign in with, and what it uses when nothing is picked for this eval. */
export interface SignIn {
  readonly active?: string | null;
  readonly offered: RefinementCredentials["clis"][number]["credentials"];
  /** The choice saved for the lane, else for the workflow. */
  readonly saved: CredentialChoice | undefined;
  /** What the select calls picking nothing. */
  readonly unpicked: string;
  /** Why a start with nothing picked would be refused, or null when it would not. */
  readonly problem: string | null;
}

/** The sign-ins and keys of one role on *cli*; null until they are read. */
export function signInOf(
  read: RefinementCredentials | undefined,
  { role, cli, cliName, lane, workflowName }: { role: string; cli: string; cliName: string; lane: string; workflowName: string },
): SignIn | null {
  const { offered, saved, pick: plugins, active } = roleCredential(read, "eval-creator", role, cli, lane);
  if (!offered) return null;
  const fallback = offered.credentials.find((each) => each.credential_id === offered.default_id);
  // Review note: an eval's builder and solver find the refinement pick here too, after the eval creator's own.
  let unpicked = fallback ? `Your default: ${fallback.label}` : "Your default";
  if (saved) unpicked = `Saved for ${saved.lane || workflowName}: ${choiceName(saved)}`;
  else if (plugins) unpicked = `From Settings, Plugins: ${choiceName(plugins)}`;
  let problem: string | null = null;
  const kept = saved ?? plugins;
  if (kept) {
    if (kept.problem) {
      const why = kept.problem === "choice_removed" ? "was removed" : `has expired or can't run ${cliName}`;
      problem = `The ${saved ? "saved one" : "one picked under Settings, Plugins"} ${why}. Choose another.`;
    }
  } else if (!offered.credentials.length) problem = `No sign-in or key for ${cliName}. Add one in Settings.`;
  else if (offered.default_problem === "credential_ambiguous") problem = `You have more than one for ${cliName}. Choose one.`;
  else if (offered.default_problem) problem = `Your default can't run ${cliName} here. Choose one.`;
  return { active, offered: offered.credentials, saved, unpicked, problem };
}

/** A role's harness, model and effort, and which sign-in or key it runs on for this eval. */
export function EvalRoleField({ userId, setting, agent, onAgent, onCli, signIn, picked, gone, onPick, help }: {
  userId: string;
  /** The role as a setting: its CLIs with the models each one lists. */
  setting: RefinementSetting;
  agent: RoleAgent;
  onAgent: (agent: RoleAgent) => void;
  /** Another CLI was chosen, which brings its own model. */
  onCli: (cli: string) => void;
  signIn: SignIn | null;
  /** The credential picked for this eval, or "". */
  picked: string;
  /** The picked credential is no longer offered, so the owner must choose again. */
  gone?: boolean;
  onPick: (credentialId: string) => void;
  help?: string;
}) {
  const id = useId();
  const active = gone ? signIn?.active : picked || signIn?.active;
  return (
    <div role="group" aria-label={setting.label} className={`grid gap-2 py-2.5 @[52rem]:items-center ${ROLE_ROW_GRID}`}>
      <span className="text-[12px] font-medium text-muted">{setting.label}</span>
      <HarnessSelect
        setting={setting}
        value={agent.cli}
        savedCli={agent.cli}
        onChange={onCli}
        labelClassName="font-mono text-[10.5px] text-faint @[52rem]:sr-only"
        selectClassName="input h-8 w-full text-[12px]"
      />
      <div className="@container min-w-0">
        <LoopModelCombobox
          userId={userId}
          cli={agent.cli}
          credentials={signIn?.offered}
          active={active}
          rolesToCheck={!gone && active && (picked || !signIn?.problem) ? [{ label: setting.label, active }] : undefined}
          models={setting.choices.find((choice) => choice.value === agent.cli)?.models ?? []}
          model={agent.model}
          effort={agent.effort}
          defaultEffort="CLI's default"
          onModel={(model, levels, credentialId) => onAgent({
            ...agent,
            model,
            credentialId,
            effort: levels.includes(agent.effort) ? agent.effort : "",
          })}
          onEffort={(effort) => onAgent({ ...agent, effort })}
        >
          {(model, effort) => (
            <div className={`grid min-w-0 gap-2 ${MODEL_EFFORT_GRID}`}>
              <div className="min-w-0">{model}</div>
              <div className="min-w-0">{effort}</div>
            </div>
          )}
        </LoopModelCombobox>
      </div>
      {signIn ? (
        <div className="grid min-w-0 gap-1">
          <label htmlFor={id} className="font-mono text-[10.5px] text-faint @[52rem]:sr-only">
            Sign-in or key
          </label>
          <select id={id} className="input h-8 w-full text-[12px]" value={picked} onChange={(event) => onPick(event.target.value)}>
            <option value="">{signIn.unpicked}</option>
            {gone ? <option value={picked} disabled>Unavailable</option> : null}
            {signIn.offered.map((each) => (
              <option key={each.credential_id} value={each.credential_id}>
                {credentialLabel(each)}
              </option>
            ))}
          </select>
        </div>
      ) : null}
      {gone && signIn ? (
        <p className="text-[11.5px] text-warn @[52rem]:col-span-3 @[52rem]:col-start-2">Choose an available sign-in or key.</p>
      ) : null}
      {gone && !signIn ? (
        <p className="text-[11.5px] text-warn @[52rem]:col-span-3 @[52rem]:col-start-2">
          No sign-in or key is offered for this CLI. Choose another CLI, or press Start over to drop this pick.
        </p>
      ) : null}
      {signIn && !picked && signIn.problem ? (
        <p className="text-[11.5px] text-warn @[52rem]:col-span-3 @[52rem]:col-start-2">{signIn.problem}</p>
      ) : null}
      {help ? <p className="text-[11px] text-muted @[52rem]:col-span-3 @[52rem]:col-start-2">{help}</p> : null}
    </div>
  );
}
