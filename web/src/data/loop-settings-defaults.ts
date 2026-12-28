import defaultsDocument from "./loop-settings-defaults.json";
import { appCli, parseRefinementSettings, type RefinementSettings, type SettingModel } from "./refinement-client";

/** Verbatim dev Loop settings defaults (`print_settings.py`), shown read-only before refinement is switched on. */
export const DEFAULT_LOOP_SETTINGS: RefinementSettings = parseRefinementSettings(defaultsDocument, "new");

/** Restore a shadowed built-in's levels for other models, keeping the override's own efforts separate. */
export function cliEfforts(cli: string, models: readonly SettingModel[]) {
  const harness = appCli(cli);
  const proxy = harness === "claude-code" || harness === "codex" ? ["none", "minimal"] : [];
  const defaults = DEFAULT_LOOP_SETTINGS.workflow.find((setting) => setting.name === "cli");
  const builtins = defaults?.choices.find((choice) => harness && appCli(choice.value) === harness)?.models;
  return new Set([...proxy, ...models.flatMap((model) => {
    if (!model.added) return model.efforts;
    return builtins?.find((entry) => entry.value === model.value)?.efforts ?? [];
  })]);
}
