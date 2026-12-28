"use client";

import { useId, type ReactNode } from "react";

import { AgentDropdown, DropdownGroup, DropdownRow } from "@/components/agent-dropdown";
import type { AgentPick, RefinementSetting } from "@/data/refinement-client";

/** An agent being picked; `model` is null between picking a CLI and picking its model. */
export interface AgentDraft {
  readonly cli: string;
  readonly model: string | null;
  readonly effort: string;
}

/** What an empty model or effort means. */
const CLI_DEFAULT = "CLI's default";
/** The drop-down's words where it lists models alone. */
const MODEL_NAMES = { held: "Model", searched: "model" };

/** A picked model in words. */
function modelText(pick: AgentDraft): string {
  return pick.model === null ? "Choose a model" : pick.model || CLI_DEFAULT;
}

/** An agent's CLI, model and effort in words, for someone who gets no control. */
export function agentText(setting: RefinementSetting, pick: AgentPick): string {
  const cli = setting.choices.find((choice) => choice.value === pick.cli)?.label ?? pick.cli;
  return [cli, modelText(pick), pick.effort].filter(Boolean).join(" · ");
}

/** CLI selector shared between stacked Loop settings and horizontal eval role rows. */
export function HarnessSelect({ setting, value, savedCli, onChange, labelClassName, selectClassName }: {
  setting: RefinementSetting;
  value: string;
  savedCli: string;
  onChange: (cli: string) => void;
  labelClassName?: string;
  selectClassName?: string;
}) {
  const harnessId = useId();
  return (
    <div className="grid min-w-0 gap-1">
      <label htmlFor={harnessId} className={labelClassName ?? "font-mono text-[10.5px] text-faint"}>
        Harness
      </label>
      <select
        id={harnessId}
        className={selectClassName ?? "h-7 max-w-[280px] rounded-sm border border-[var(--field-border)] bg-elev px-2 font-mono text-xs text-muted"}
        value={value}
        onChange={(event) => onChange(event.target.value)}
      >
        {setting.choices.map((choice) => (
          <option key={choice.value} value={choice.value}>{choice.label}</option>
        ))}
        {/* A saved CLI the list lacks would otherwise show as another one. */}
        {setting.choices.some((choice) => choice.value === savedCli) ? null : (
          <option value={savedCli} disabled>{savedCli ? `${savedCli} — not offered` : "Choose a CLI"}</option>
        )}
      </select>
    </div>
  );
}

/** The Harness box for the CLI, then one drop-down for its model with the effort beside it, from the record's choices. */
export function AgentSettingField({ setting, draft, onDraft, onPick, children }: {
  setting: RefinementSetting;
  children?: ReactNode;
  draft: AgentDraft | null;
  /** A choice that saves nothing yet; null drops it. */
  onDraft: (draft: AgentDraft | null) => void;
  /** A whole agent, to save. */
  onPick: (pick: AgentPick) => void;
}) {
  // The service's format makes an agent's value an object, never null.
  const saved = setting.value as AgentPick;
  const pick = draft ?? saved;
  const models = setting.choices.find((choice) => choice.value === pick.cli)?.models ?? [];
  const everyEffort = [...new Set(models.flatMap((model) => model.efforts))];
  /** The efforts *model* takes; the CLI's own default model may be any of them. */
  const effortsOf = (model: string) => (model ? (models.find((each) => each.value === model)?.efforts ?? []) : everyEffort);
  const efforts = pick.model === null ? [] : effortsOf(pick.model);
  return (
    <div className="grid min-w-0 gap-2">
      <HarnessSelect
        setting={setting}
        value={pick.cli}
        savedCli={saved.cli}
        // Another CLI takes neither the model nor the effort; the saved one brings back the saved agent.
        onChange={(cli) => onDraft(cli === saved.cli ? null : { cli, model: null, effort: "" })}
      />
      {children ?? <AgentDropdown
        summary={modelText(pick)}
        names={MODEL_NAMES}
        beside={
          <select
            className="input text-[12px]"
            aria-label="Effort"
            value={pick.effort}
            disabled={pick.model === null}
            onChange={(event) => onPick({ cli: pick.cli, model: pick.model ?? "", effort: event.target.value })}
          >
            <option value="">{CLI_DEFAULT}</option>
            {[...new Set([...efforts, pick.effort])].filter(Boolean).map((effort) => (
              <option key={effort} value={effort}>{effort}</option>
            ))}
          </select>
        }
      >
        <div role="listbox" aria-label="Model results" className="grid max-h-[50vh] min-w-0 gap-0.5 overflow-y-auto">
          <DropdownGroup title="Model">
            {pick.model && !models.some((model) => model.value === pick.model) ? (
              <DropdownRow label={pick.model} detail="not offered" selected disabled />
            ) : null}
            {["", ...models.map((model) => model.value)].map((model) => (
              <DropdownRow
                key={model}
                label={model || CLI_DEFAULT}
                selected={model === pick.model}
                onPick={() => {
                  if (model !== pick.model) {
                    onPick({ cli: pick.cli, model, effort: effortsOf(model).includes(pick.effort) ? pick.effort : "" });
                  }
                }}
              />
            ))}
          </DropdownGroup>
        </div>
      </AgentDropdown>}
    </div>
  );
}
