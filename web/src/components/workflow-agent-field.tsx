"use client";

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

/** An agent's CLI and model in words, with *effort* where one is given. */
export function agentText(setting: RefinementSetting, pick: AgentDraft, effort = ""): string {
  const cli = setting.choices.find((choice) => choice.value === pick.cli)?.label ?? pick.cli;
  const model = pick.model === null ? "Choose a model" : pick.model || CLI_DEFAULT;
  return [cli, model, effort].filter(Boolean).join(" · ");
}

/** One drop-down for the CLI and its model, with the effort beside it; only the record's choices are offered. */
export function AgentSettingField({ setting, draft, onDraft, onPick }: {
  setting: RefinementSetting;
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
    <AgentDropdown
      summary={agentText(setting, pick)}
      searchLabel="Search CLI or model"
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
      <div role="listbox" aria-label="Agent results" className="grid max-h-[50vh] min-w-0 gap-0.5 overflow-y-auto">
        <DropdownGroup title="CLI">
          {setting.choices.map((choice) => (
            <DropdownRow
              key={choice.value}
              label={choice.label}
              selected={choice.value === pick.cli}
              // Another CLI takes neither the model nor the effort; the saved one brings back the saved agent.
              onPick={() => {
                if (choice.value === pick.cli) return;
                onDraft(choice.value === saved.cli ? null : { cli: choice.value, model: null, effort: "" });
              }}
            />
          ))}
        </DropdownGroup>
        <DropdownGroup title="Model">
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
    </AgentDropdown>
  );
}
