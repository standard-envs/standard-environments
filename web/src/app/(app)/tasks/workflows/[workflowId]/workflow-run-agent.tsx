"use client";

import Link from "next/link";
import { useContext, useState } from "react";

import { workflowSettingsHref } from "@/app/(app)/tasks/workflows/workflow-addresses";
import { LoopModelCombobox } from "@/components/loop-model-combobox";
import { LaneAgentCatalog } from "@/components/loop-settings";
import { refinementRoles, useRefinementCredentials } from "@/components/workflow-credential-field";
import { Failure } from "@/components/workflow-refinement";
import type { AgentPick, SettingChoice } from "@/data/refinement-client";

interface RunPick extends AgentPick {
  credentialId?: string;
}

/** Read the lane credentials once a run has a CLI override. */
function RunModel({ userId, workflowId, lane, cli, pick, setPick, modelLabel, effortLabel }: {
  userId: string;
  workflowId: string;
  lane: string;
  cli: SettingChoice;
  pick: RunPick;
  setPick: (pick: RunPick) => void;
  modelLabel: string;
  effortLabel: string;
}) {
  const { data, isFetched, isError, refetch } = useRefinementCredentials(userId, workflowId, lane, true);
  if (!isFetched) return <span role="status" className="text-xs text-faint">Loading models…</span>;
  const roles = refinementRoles(data, cli.value, lane);
  const [, { offered, active }] = roles;
  const settingsLink = <Link className="text-accent underline" href={workflowSettingsHref(workflowId, lane)}>lane settings</Link>;
  // Refine accepts no credential override. Admission checks the saved keys, which may also list this model.
  const other = pick.credentialId && roles.some((role) => pick.credentialId !== role.active);
  return (
    <LoopModelCombobox
      userId={userId} cli={cli.value} models={cli.models ?? []} credentials={offered?.credentials}
      active={pick.credentialId ?? active} model={pick.model} label={modelLabel} effort={pick.effort} effortLabel={effortLabel}
      defaultEffort="Lane default"
      rolesToCheck={isError || !offered ? undefined : roles} settingsLink={other ? undefined : settingsLink}
      onModel={(model, levels, credentialId) => setPick({
        cli: pick.cli, model, effort: levels.includes(pick.effort) ? pick.effort : "",
        credentialId,
      })}
      onEffort={(effort) => setPick({ ...pick, effort })}
    >
      {(model, effort) => (
        <>
          <div className="grid min-w-0 flex-1 basis-[14rem] gap-1 text-[11px] text-muted">
            <span>{modelLabel}</span>
            {model}
            {isError ? <Failure text="Could not load your sign-ins and keys." onRetry={() => void refetch()} /> : null}
            {other ? (
              <p className="text-warn">
                This run uses the saved credentials. Change them in {settingsLink}.
              </p>
            ) : null}
          </div>
          <label className="grid min-w-0 gap-1 text-[11px] text-muted">
            <span>{effortLabel}</span>
            {effort}
          </label>
        </>
      )}
    </LoopModelCombobox>
  );
}

/** Keep the override on this run and submit only the three fields Refine accepts. */
export function useRunAgent(offered: boolean, disabled: boolean) {
  const catalog = useContext(LaneAgentCatalog);
  const [pick, setPick] = useState<RunPick>();
  const choices = offered ? catalog?.choices : undefined;
  const cli = choices?.find((choice) => choice.value === pick?.cli);
  const models = cli?.models ?? [];
  const selected = models.find((model) => model.value === pick?.model) ?? models[0];
  const model = pick?.credentialId ? pick.model : selected?.value ?? "";
  // The picker offers the account's current levels. Only service choices need rechecking against the lane list.
  const effort = pick && (pick.credentialId || selected?.efforts.includes(pick.effort)) ? pick.effort : "";
  // Refine checks the saved roles at admission. A pending or failed picker read must leave the override usable.
  const agent = cli ? { cli: cli.value, model, effort } : undefined;

  // Forget removed service choices so a later catalog cannot silently restore them.
  if (pick && (!cli || pick.model !== model || pick.effort !== effort)) setPick(agent);
  if (!catalog || !choices) return { cliControl: null, modelPanel: null, agent: undefined };

  const cliControl = (
    <select
      aria-label={catalog.cli}
      disabled={disabled}
      className="input h-8 max-w-[11.5rem] text-xs"
      value={cli?.value ?? ""}
      onChange={(event) => {
        const next = event.target.value;
        setPick(next ? { cli: next, model, effort } : undefined);
      }}
    >
      <option value="">On the lane&apos;s CLI</option>
      {choices.map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
    </select>
  );
  const modelPanel = cli && agent ? (
    <fieldset
      disabled={disabled}
      className="flex min-w-0 max-w-full flex-wrap items-end gap-3 rounded-[var(--radius)] border border-border-soft bg-elev/40 px-3 py-2"
    >
      <RunModel
        userId={catalog.userId} workflowId={catalog.workflowId} lane={catalog.lane}
        cli={cli} pick={{ ...pick, ...agent }} setPick={setPick} modelLabel={catalog.model} effortLabel={catalog.effort}
      />
    </fieldset>
  ) : null;
  return { cliControl, modelPanel, agent };
}
