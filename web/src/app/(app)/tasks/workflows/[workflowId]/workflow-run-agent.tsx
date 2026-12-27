"use client";

import { useContext, useState } from "react";

import { LaneAgentCatalog } from "@/components/loop-settings";
import type { AgentPick } from "@/data/refinement-client";

/** Keep the selection on this run and send exactly what the current options show. */
export function useRunAgent(offered: boolean, disabled: boolean) {
  // Review note: the workflow's Runs tab lists lane links. The lane page renders
  // WorkflowPageRun under that lane's LoopSettingsCard.
  const catalog = useContext(LaneAgentCatalog);
  const [pick, setPick] = useState<AgentPick>();
  const choices = offered ? catalog?.choices : undefined;
  const cli = choices?.find((choice) => choice.value === pick?.cli);
  const models = cli?.models ?? [];
  const selected = models.find((model) => model.value === pick?.model) ?? models[0];
  const model = selected?.value ?? "";
  const efforts = selected?.efforts ?? [];
  const effort = pick && efforts.includes(pick.effort) ? pick.effort : "";

  // Forget removed choices on redraw so a later catalog cannot silently select them again.
  if (pick && (!cli || pick.model !== model || pick.effort !== effort)) {
    setPick(cli ? { cli: cli.value, model, effort } : undefined);
  }
  if (!catalog || !choices) return { fields: null, agent: undefined };

  const visible = { cli: cli?.value ?? "", model, effort };
  /** Show the service's choices, allowing a blank CLI or effort. */
  const select = (field: keyof AgentPick, options: readonly { value: string; label?: string }[]) => (
    <label className="grid min-w-0 gap-1 text-[11px] text-muted">
      {catalog[field]}
      <select
        className="input max-w-full text-xs"
        value={visible[field]}
        onChange={(event) => {
          const next = { ...visible, [field]: event.target.value };
          setPick(next.cli ? next : undefined);
        }}
      >
        {field !== "model" ? <option value="" /> : null}
        {options.map(({ value, label }) => <option key={value} value={value}>{label ?? value}</option>)}
      </select>
    </label>
  );
  const fields = (
    <fieldset disabled={disabled} className="flex min-w-0 flex-wrap items-center gap-2">
      {select("cli", choices)}
      {cli ? select("model", models) : null}
      {cli ? select("effort", efforts.map((value) => ({ value }))) : null}
    </fieldset>
  );
  return { fields, agent: cli ? visible : undefined };
}
