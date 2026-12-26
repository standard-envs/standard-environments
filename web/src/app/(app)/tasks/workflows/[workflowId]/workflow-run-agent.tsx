"use client";

import { useContext, useState } from "react";

import { LaneAgentCatalog } from "@/components/loop-settings";
import type { AgentPick } from "@/data/refinement-client";

/** Keep the selection on this run and send exactly what the current options show. */
export function useRunAgent(offered: boolean, disabled: boolean) {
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

  const fields = (
    <fieldset disabled={disabled} className="flex min-w-0 flex-wrap items-center gap-2">
      <label className="grid min-w-0 gap-1 text-[11px] text-muted">
        {catalog.cli}
        <select
          className="input max-w-full text-xs"
          value={cli?.value ?? ""}
          onChange={(event) => {
            const value = event.target.value;
            setPick(value ? { cli: value, model, effort } : undefined);
          }}
        >
          <option value="" />
          {choices.map((choice) => <option key={choice.value} value={choice.value}>{choice.label}</option>)}
        </select>
      </label>
      {cli ? (
        <>
          <label className="grid min-w-0 gap-1 text-[11px] text-muted">
            {catalog.model}
            <select
              className="input max-w-full text-xs"
              value={model}
              onChange={(event) => setPick({ cli: cli.value, model: event.target.value, effort })}
            >
              {models.map(({ value }) => <option key={value} value={value}>{value}</option>)}
            </select>
          </label>
          <label className="grid min-w-0 gap-1 text-[11px] text-muted">
            {catalog.effort}
            <select
              className="input max-w-full text-xs"
              value={effort}
              onChange={(event) => setPick({ cli: cli.value, model, effort: event.target.value })}
            >
              <option value="" />
              {efforts.map((value) => <option key={value} value={value}>{value}</option>)}
            </select>
          </label>
        </>
      ) : null}
    </fieldset>
  );
  return { fields, agent: cli ? { cli: cli.value, model, effort } : undefined };
}
