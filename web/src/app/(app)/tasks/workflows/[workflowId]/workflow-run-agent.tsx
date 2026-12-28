"use client";

import Link from "next/link";
import { useContext, useState } from "react";

import { workflowSettingsHref } from "@/app/(app)/tasks/workflows/workflow-addresses";
import { LoopModelCombobox } from "@/components/loop-model-combobox";
import { LaneAgentCatalog } from "@/components/loop-settings";
import { useRefinementCredentials } from "@/components/workflow-credential-field";
import { Failure } from "@/components/workflow-refinement";
import { roleCredential, type AgentPick, type SettingChoice } from "@/data/refinement-client";

interface RunPick extends AgentPick {
  credentialId?: string;
  levels?: readonly string[];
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
  const { offered, active } = roleCredential(data, "workflow-refinement", "builder", cli.value, lane);
  const planner = roleCredential(data, "workflow-refinement", "planner", cli.value, lane);
  // Refine accepts no credential override. Admission checks the saved keys, which may also list this model.
  const other = pick.credentialId && (pick.credentialId !== active || pick.credentialId !== planner.active);
  return (
    <LoopModelCombobox
      userId={userId} cli={cli.value} models={cli.models ?? []} credentials={offered?.credentials}
      active={pick.credentialId ?? active} model={pick.model} label={modelLabel} effort={pick.effort} effortLabel={effortLabel}
      onModel={(model, levels, credentialId) => setPick({
        cli: pick.cli, model, effort: levels.includes(pick.effort) ? pick.effort : "",
        ...(credentialId ? { credentialId, levels } : {}),
      })}
      onEffort={(effort) => setPick({ ...pick, effort })}
    >
      {(model, effort) => (
        <>
          <div className="grid min-w-0 flex-1 gap-1 text-[11px] text-muted">
            {modelLabel}
            {model}
            {isError ? <Failure text="Could not load your sign-ins and keys." onRetry={() => void refetch()} /> : null}
            {other ? (
              <p className="text-warn">
                This run uses the saved credentials. Change them in{" "}
                <Link className="text-accent underline" href={workflowSettingsHref(workflowId, lane)}>lane settings</Link>.
              </p>
            ) : null}
          </div>
          <label className="grid min-w-0 gap-1 text-[11px] text-muted">{effortLabel}{effort}</label>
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
  const levels = pick?.levels ?? selected?.efforts ?? [];
  const effort = pick && levels.includes(pick.effort) ? pick.effort : "";
  const agent = cli ? { cli: cli.value, model, effort } : undefined;

  // Forget removed service choices so a later catalog cannot silently restore them.
  if (pick && (!cli || pick.model !== model || pick.effort !== effort)) setPick(agent);
  if (!catalog || !choices) return { fields: null, agent: undefined };

  const fields = (
    <fieldset disabled={disabled} className="flex min-w-0 flex-wrap items-start gap-2">
      <label className="grid min-w-0 gap-1 text-[11px] text-muted">
        {catalog.cli}
        <select className="input max-w-full text-xs" value={cli?.value ?? ""} onChange={(event) => {
          const next = event.target.value;
          setPick(next ? { cli: next, model, effort } : undefined);
        }}>
          <option value="" />
          {choices.map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>
      {cli && agent ? (
        <RunModel
          userId={catalog.userId} workflowId={catalog.workflowId} lane={catalog.lane}
          cli={cli} pick={{ ...pick, ...agent }} setPick={setPick} modelLabel={catalog.model} effortLabel={catalog.effort}
        />
      ) : null}
    </fieldset>
  );
  return { fields, agent };
}
