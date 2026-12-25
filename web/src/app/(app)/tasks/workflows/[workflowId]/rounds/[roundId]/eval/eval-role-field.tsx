"use client";

import { useId } from "react";

import { AgentSettingField } from "@/components/workflow-agent-field";
import { choiceName } from "@/components/workflow-credential-field";
import type { CredentialKind } from "@/contracts";
import { appCli, type CredentialChoice, picksFor, type RefinementCredentials, type RefinementSetting } from "@/data/refinement-client";
import { KIND_LABEL } from "@/lib/credential-catalog";

/** One role's CLI and model as the form holds them; `model` is null until one is picked. */
export interface RoleAgent {
  readonly cli: string;
  readonly model: string | null;
  readonly effort: string;
}

/** What one role can sign in with, and what it uses when nothing is picked for this eval. */
export interface SignIn {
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
  const name = appCli(cli);
  const offered = read?.clis.find((each) => each.cli === name);
  if (!read || !offered) return null;
  const mine = read.choices.filter((choice) => choice.role === role && choice.cli === name);
  const saved = mine.find((choice) => choice.lane === lane) ?? mine.find((choice) => choice.lane === "");
  const fallback = offered.credentials.find((each) => each.credential_id === offered.default_id);
  // Review note: an eval's builder and solver find the refinement pick here too, after the eval creator's own.
  const plugins = picksFor(read, "eval-creator", role).find((pick) => pick.agent.cli === name);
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
  return { offered: offered.credentials, saved, unpicked, problem };
}

/** A role's harness, model and effort, and which sign-in or key it runs on for this eval. */
export function EvalRoleField({ setting, agent, onAgent, onCli, signIn, picked, onPick, help }: {
  /** The role as a setting: its CLIs with the models each one lists. */
  setting: RefinementSetting;
  agent: RoleAgent;
  onAgent: (agent: RoleAgent) => void;
  /** Another CLI was chosen, which brings its own model. */
  onCli: (cli: string) => void;
  signIn: SignIn | null;
  /** The credential picked for this eval, or "". */
  picked: string;
  onPick: (credentialId: string) => void;
  help?: string;
}) {
  const id = useId();
  return (
    <div role="group" aria-label={setting.label} className="grid gap-2 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
      <span className="self-start text-[12px] text-muted">{setting.label}</span>
      <div className="min-w-0 space-y-2">
        <AgentSettingField
          modelRequired
          setting={{ ...setting, value: agent }}
          draft={null}
          onDraft={(draft) => draft && onCli(draft.cli)}
          onPick={onAgent}
        />
        {signIn ? (
          <div className="space-y-1">
            <label htmlFor={id} className="block font-mono text-[10.5px] text-faint">
              Sign-in or key
            </label>
            <select id={id} className="input max-w-full text-[12px]" value={picked} onChange={(event) => onPick(event.target.value)}>
              <option value="">{signIn.unpicked}</option>
              {signIn.offered.map((each) => (
                <option key={each.credential_id} value={each.credential_id}>
                  {each.label} · {KIND_LABEL[each.kind as CredentialKind] ?? each.kind}
                </option>
              ))}
            </select>
            {!picked && signIn.problem ? <p className="text-[11.5px] text-warn">{signIn.problem}</p> : null}
          </div>
        ) : null}
        {help ? <p className="text-[11px] text-muted">{help}</p> : null}
      </div>
    </div>
  );
}
