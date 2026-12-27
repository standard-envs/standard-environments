import type {
  AgentCatalogModel,
  AgentRosterEntry,
  LaunchOption,
  LaunchOptionValue,
  PackageSelectedField,
  RunTargetSelection,
} from "@/contracts";
import { agentOffersSelfHostedModel, isByokRoute, ownKeyCatalogModel } from "@/lib/harness-routing";
import { isSelfHostedAlias } from "@/lib/self-hosted";

/** The launch option a run's reasoning level rides on (`reasoning_effort_kwarg`). */
export const EFFORT_OPTION = "reasoning_effort";

/** Catalog field carrying discrete selectable context-window token sizes. */
export const CATALOG_CONTEXT_WINDOWS = "context_windows";

/** An endpoint is selected by its deployment alias and carries no saved key. */
export function endpointPick(target: RunTargetSelection): boolean {
  return !target.credentialId && isSelfHostedAlias(target.providerModelId ?? "");
}

/** Render a whole-token context window in compact `k` form when divisible by 1000. */
export function formatContextWindow(tokens: number): string {
  return tokens >= 1000 && tokens % 1000 === 0 ? `${tokens / 1000}k` : String(tokens);
}

/** A catalog-bound option's vocabulary is the picked model's; the rest is Harbor's. */
export function launchOptionChoices(
  option: LaunchOption,
  model?: AgentCatalogModel,
): readonly string[] {
  if (option.catalogField === "efforts") return model?.efforts ?? [];
  if (option.catalogField === CATALOG_CONTEXT_WINDOWS) {
    return (model?.contextWindows ?? []).map(String);
  }
  return option.choices;
}

/** A required option the picked model has choices for: a run names its level,
 *  so a model's default is no choice and a launch that leaves it unset is refused. */
export function launchOptionRequired(
  option: LaunchOption,
  model?: AgentCatalogModel,
): boolean {
  return option.required === true && launchOptionChoices(option, model).length > 0;
}

/** The sole required effort a model's own ID already encodes, leaving no second choice to ask for. */
export function fixedLaunchOptionValue(
  option: LaunchOption,
  model?: AgentCatalogModel,
): string | undefined {
  if (option.name !== EFFORT_OPTION || !launchOptionRequired(option, model)) {
    return undefined;
  }
  const choices = launchOptionChoices(option, model);
  return choices.length === 1 && model?.providerModelId.endsWith(`-${choices[0]}`)
    ? choices[0]
    : undefined;
}

/** Fill unset required effort options whose single legal level is encoded by the model ID. */
export function withFixedLaunchOptions(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  model?: AgentCatalogModel,
): RunTargetSelection {
  if (target.keepsDefaultEffort) return target;
  let next = target;
  for (const option of offeredLaunchOptions(agent, target, model)) {
    const fixed = fixedLaunchOptionValue(option, model);
    if (fixed !== undefined && next.options?.[option.name] === undefined) {
      next = withLaunchOption(next, option.name, fixed);
    }
  }
  return next;
}

/** Use the model default for catalog-bound native options. */
export function launchOptionDefault(
  option: LaunchOption,
  model?: AgentCatalogModel,
): LaunchOptionValue | undefined {
  if (option.catalogField === "efforts") return model?.defaultEffort;
  if (option.catalogField === CATALOG_CONTEXT_WINDOWS) {
    return model?.contextLength ?? undefined;
  }
  return option.default;
}

/** Gateway controls require provider support and values shared by the model and harness;
 *  a plugin's pick of a model that lists no levels takes the harness's own, or none. */
export function offeredLaunchOptions(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  model?: AgentCatalogModel,
): readonly LaunchOption[] {
  if (target.gateway) {
    if (!model?.provider) return [];
    const local = endpointPick(target);
    return (agent.launchOptions ?? []).flatMap((option): readonly LaunchOption[] => {
      if (!option.gatewayProviders?.includes(model.provider!)) return [];
      // Review finding (the model may not take every level), kept: its list names none to narrow by.
      if (agent.ownLevels && !model.efforts.length && !option.catalogField && option.choices.length) {
        return [{ ...option, default: undefined, required: false }];
      }
      // A pass-through option lists nothing of its own: the model's tiers are its choices.
      const choices = option.choices.length
        ? model.efforts.filter((value) => option.choices.includes(value))
        : [...model.efforts];
      if (!choices.length && !(local && target.options?.[option.name] !== undefined)) return [];
      return [{ ...option, choices, catalogField: undefined, default: undefined, required: !local }];
    });
  }
  return (agent.launchOptions ?? []).filter(
    (option) =>
      !option.catalogField ||
      launchOptionChoices(option, model).length > 0 ||
      target.options?.[option.name] !== undefined,
  );
}

/** Set or clear one option; an empty value clears it so the agent default rules. */
export function withLaunchOption(
  target: RunTargetSelection,
  name: string,
  value: LaunchOptionValue | undefined,
): RunTargetSelection {
  const { options, ...rest } = target;
  const next: Record<string, LaunchOptionValue> = { ...(options ?? {}) };
  if (value === undefined || value === "") delete next[name];
  else next[name] = value;
  return Object.keys(next).length > 0 ? { ...rest, options: next } : rest;
}

/** The compaction switch is offered on a gateway pick when the agent's row takes a
 *  setting and the model's listed window, from any provider, is one it lands on. */
export function offersCompaction(
  agent: AgentRosterEntry | undefined,
  target: RunTargetSelection,
): boolean {
  if (!agent?.compaction || !target.gateway) return false;
  const selfHosted = agent.selfHostedModels?.models?.find(
    (candidate) => candidate.providerModelId === target.providerModelId,
  );
  const length =
    selfHosted?.contextLength ?? pickedCatalogModel(agent, target, true)?.contextLength;
  if (!length) return false;
  const most = agent.compactionMostContext ?? null;
  return length >= (agent.compactionLeastContext ?? 0) && (most === null || length <= most);
}

/** Switch a target's compaction; off is the default and is stored as absent. */
export function withCompaction(
  target: RunTargetSelection,
  on: boolean,
): RunTargetSelection {
  const next: { -readonly [K in keyof RunTargetSelection]: RunTargetSelection[K] } = {
    ...target,
  };
  delete next.compaction;
  return on ? { ...next, compaction: true } : next;
}

const PACKAGE_SELECTED_FIELDS: readonly PackageSelectedField[] = ["model", "reasoning"];

/** Filter explicit markers to fields that carry a value on the pick. */
export function normalizedSelectedFields(
  fields: readonly PackageSelectedField[] | undefined,
  hasModel: boolean,
  hasEffort: boolean,
): PackageSelectedField[] | undefined {
  const kept = fields?.length
    ? PACKAGE_SELECTED_FIELDS.filter((name) => fields.includes(name) && (name === "model" ? hasModel : hasEffort))
    : [];
  return kept.length ? kept : undefined;
}

/** Drop package-only selection markers for ordinary query keys, identity, and payloads. */
export function withoutSelectedFields<T extends RunTargetSelection | { credentialId: string }>(target: T): T {
  if (!("selectedFields" in target) || target.selectedFields === undefined) return target;
  const stripped: { -readonly [K in keyof RunTargetSelection]: RunTargetSelection[K] } = { ...target };
  delete stripped.selectedFields;
  return stripped as T;
}

/** Set or clear one explicit package-selection field, omitting `selectedFields` when empty. */
export function withSelectedField(target: RunTargetSelection, field: PackageSelectedField, on: boolean): RunTargetSelection {
  const current = target.selectedFields ?? [];
  if (on === current.includes(field)) return target;
  const next = PACKAGE_SELECTED_FIELDS.filter((name) => (name === field ? on : current.includes(name)));
  return next.length > 0 ? { ...target, selectedFields: next } : withoutSelectedFields(target);
}

/** Keep fixed effort derived once on fresh transitions, without refilling a level dropped on refresh. */
function carryWithFixed(
  agent: AgentRosterEntry,
  previous: RunTargetSelection,
  next: RunTargetSelection,
): RunTargetSelection {
  const clean = next.options?.[EFFORT_OPTION] !== undefined ? next : withSelectedField(next, "reasoning", false);
  if (clean.keepsDefaultEffort) return clean;
  const sameIdentity =
    previous.gateway === clean.gateway &&
    previous.providerModelId === clean.providerModelId &&
    previous.credentialId === clean.credentialId;
  if (sameIdentity && previous.options?.[EFFORT_OPTION] !== undefined && clean.options?.[EFFORT_OPTION] === undefined) {
    return clean;
  }
  return withFixedLaunchOptions(agent, clean, freshPickedModel(agent, clean));
}

/** A rebuilt target keeps the previous options and a switched-on compaction;
 *  model-bound options reset when either the model or route changes. */
export function carryLaunchOptions(
  agent: AgentRosterEntry,
  previous: RunTargetSelection,
  rebuilt: RunTargetSelection,
): RunTargetSelection {
  const next = previous.compaction === true ? withCompaction(rebuilt, true) : rebuilt;
  if (!previous.options || previous.gateway !== next.gateway) {
    return carryWithFixed(agent, previous, next);
  }
  if (next.gateway) {
    if (previous.providerModelId !== next.providerModelId || previous.credentialId !== next.credentialId) {
      return carryWithFixed(agent, previous, next);
    }
    // Keep a removed level visible until the user replaces it or clears it.
    if (endpointPick(next)) {
      const level = previous.options[EFFORT_OPTION];
      return withLaunchOption(level !== undefined ? next : withSelectedField(next, "reasoning", false), EFFORT_OPTION, level);
    }
    const carried = next.gatewayCatalogModel ?? previous.gatewayCatalogModel;
    const model = carried ?? (next.credentialId ? pickedCatalogModel(agent, next, true) : undefined);
    const options = model ? offeredLaunchOptions(agent, next, model) :
      (agent.launchOptions ?? []).filter((option) => option.gatewayProviders?.length);
    const kept = Object.fromEntries(
      Object.entries(previous.options).filter(([name, value]) =>
        options.some((option) => option.name === name && option.choices.includes(String(value))),
      ),
    );
    const selection = carried ? { ...next, gatewayCatalogModel: carried } : next;
    return carryWithFixed(
      agent,
      previous,
      Object.keys(kept).length ? { ...selection, options: kept } : selection,
    );
  }
  const sameModel = previous.providerModelId === next.providerModelId;
  const bound = new Set(
    (agent.launchOptions ?? [])
      .filter((option) => option.catalogField)
      .map((option) => option.name),
  );
  const kept = Object.fromEntries(
    Object.entries(previous.options).filter(
      ([name]) => sameModel || !bound.has(name),
    ),
  );
  return carryWithFixed(
    agent,
    previous,
    Object.keys(kept).length > 0 ? { ...next, options: kept } : next,
  );
}

/** An endpoint pick reads its current alias. Other picks can carry a live search row. */
export function pickedCatalogModel(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  gatewayRouted: boolean,
): AgentCatalogModel | undefined {
  /** The target's row in `models`, when the list has one. */
  const find = (models?: readonly AgentCatalogModel[]) =>
    models?.find((model) => model.providerModelId === target.providerModelId);
  if ((target.gateway || gatewayRouted) && endpointPick(target)) {
    return agentOffersSelfHostedModel(agent, target.providerModelId)
      ? find(agent.selfHostedModels?.models)
      : undefined;
  }
  if (target.gatewayCatalogModel) return target.gatewayCatalogModel;
  if (!gatewayRouted) return find(agent.modelCatalog.models);
  // A gateway pick never reads the native catalog: admission judges it by the gateway row's
  // provider and tiers. A credential has one provider, so it names one own-key route.
  const route = target.credentialId
    ? agent.modelRoutes?.find(
        (candidate) =>
          isByokRoute(candidate) && candidate.credentialId === target.credentialId,
      )
    : undefined;
  const own = route?.catalog.freshness === "fresh" && target.providerModelId
    ? ownKeyCatalogModel(route, target.providerModelId)
    : find(route?.catalog.models);
  return own ?? find(agent.gatewayModels?.models);
}

/** The picked model when its own catalog source is fresh enough to derive a fixed effort. */
export function freshPickedModel(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
): AgentCatalogModel | undefined {
  if (!target.providerModelId) return undefined;
  if (!target.gateway) {
    return agent.modelCatalog.freshness === "fresh"
      ? pickedCatalogModel(agent, target, false)
      : undefined;
  }
  if (endpointPick(target)) return undefined;
  if (target.gatewayCatalogModel) {
    return target.modelFreshness === "fresh" ? target.gatewayCatalogModel : undefined;
  }
  if (target.credentialId) {
    const route = agent.modelRoutes?.find(
      (candidate) => isByokRoute(candidate) && candidate.credentialId === target.credentialId,
    );
    return route?.catalog.freshness === "fresh"
      ? ownKeyCatalogModel(route, target.providerModelId)
      : undefined;
  }
  return agent.gatewayModels?.freshness === "fresh"
    ? pickedCatalogModel(agent, target, true)
    : undefined;
}

/** A refusal's words for an unset required option; the team planner matches them to spot a missing level. */
export function unsetOptionWords(name: string): string {
  return `needs a ${name.replaceAll("_", " ")}`;
}

/** The launch-time refusal for a target's options, mirroring the server's rules;
 *  `alone` says the target is the whole order, since options fit one target only. */
export function launchOptionRefusal(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  model?: AgentCatalogModel,
  gatewayRouted: boolean = Boolean(target.gateway),
  alone: boolean = true,
): string | null {
  const entries = Object.entries(target.options ?? {});
  const missing = offeredLaunchOptions(
    agent,
    gatewayRouted ? { ...target, gateway: "litellm" } : target,
    model,
  ).find(
    (option) =>
      launchOptionRequired(option, model) &&
      target.options?.[option.name] === undefined &&
      // A campaign locked at the CLI's default sends no level, as the round it fills ran.
      !(target.keepsDefaultEffort && option.name === EFFORT_OPTION),
  );
  if (missing) {
    const id = gatewayRouted && target.credentialId ? target.providerModelId : model?.providerModelId;
    const needs = `${id ?? target.providerModelId ?? agent.name} ${unsetOptionWords(missing.name)}`;
    // A direct OpenRouter target cannot carry a tier-bound level (`_direct_target_without_effort`).
    if (!gatewayRouted && missing.catalogField === "efforts" && agent.credentialProvider === "openrouter") {
      return `${needs}; a direct OpenRouter target cannot carry one, so launch it through the gateway${alone ? "" : ", one target per launch"}.`;
    }
    return alone
      ? `${needs}; pick one of its tiers.`
      : `${needs}; a level applies to one target per launch, so launch it on its own.`;
  }
  if (entries.length === 0) return null;
  if (gatewayRouted) {
    // With no row, only an option no gateway takes is sure to fail; admission judges the rest.
    // An id's prefix is no provider: the platform page lists OpenRouter rows by bare id.
    const offered = model
      ? offeredLaunchOptions(agent, { ...target, gateway: "litellm" }, model)
      : (agent.launchOptions ?? []).filter((option) => option.gatewayProviders?.length);
    for (const [name, value] of entries) {
      const option = offered.find((candidate) => candidate.name === name);
      if (!option || (model && !option.choices.length)) return `${agent.name} cannot set ${name.replaceAll("_", " ")} on this route.`;
      if (model && !option.choices.includes(String(value))) {
        return `Launch option ${name} does not accept ${String(value)}.`;
      }
    }
    return null;
  }
  const declared = new Map(
    (agent.launchOptions ?? []).map((option) => [option.name, option] as const),
  );
  for (const [name, value] of entries) {
    const option = declared.get(name);
    if (!option) return `${agent.name} does not accept launch option ${name}.`;
    if (option.kind === "int" && !Number.isInteger(value)) {
      return `Launch option ${name} needs a whole number.`;
    }
    if (option.kind === "int" && option.catalogField) {
      const choices = launchOptionChoices(option, model);
      if (model && !choices.includes(String(value))) {
        return `${name} ${String(value)} is not offered for ${model.providerModelId}.`;
      }
    }
    if (option.kind === "bool" && typeof value !== "boolean") {
      return `Launch option ${name} is on or off.`;
    }
    if (option.kind === "enum") {
      const choices = launchOptionChoices(option, model);
      if (option.catalogField) {
        if (model && !choices.includes(String(value))) {
          return `${name} ${String(value)} is not offered for ${model.providerModelId}.`;
        }
      } else if (!choices.includes(String(value))) {
        return `Launch option ${name} does not accept ${String(value)}.`;
      }
    }
  }
  return null;
}
