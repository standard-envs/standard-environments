"use client";

import type {
  AgentCatalogModel,
  AgentRosterEntry,
  LaunchOption,
  LaunchOptionValue,
  RunTargetSelection,
} from "@/contracts";
import {
  CATALOG_CONTEXT_WINDOWS,
  EFFORT_OPTION,
  endpointPick,
  fixedLaunchOptionValue,
  formatContextWindow,
  launchOptionChoices,
  launchOptionDefault,
  launchOptionRequired,
  offeredLaunchOptions,
  withLaunchOption,
  withSelectedField,
} from "@/lib/launch-options";

const STYLES = {
  inline: {
    label: "flex items-center gap-2 font-mono text-[10px] text-faint",
    control:
      "h-7 rounded-sm border border-[var(--field-border)] bg-elev px-2 font-mono text-xs text-muted",
  },
  stacked: {
    label: "grid gap-1 font-mono text-[10.5px] text-faint",
    control: "input",
  },
} as const;

/** One control per user-facing launch option of the target's agent, rendered
 *  from the roster's Harbor-declared schema; nothing agent-specific lives here. */
export function LaunchOptionControls({
  agent,
  target,
  model,
  variant = "inline",
  part,
  trackSelectionIntent = false,
  onChange,
}: {
  agent: AgentRosterEntry;
  target: RunTargetSelection;
  model?: AgentCatalogModel;
  variant?: keyof typeof STYLES;
  /** Only the reasoning effort, or everything but it; omitted, every option. */
  part?: "effort" | "rest";
  /** Marks deliberate reasoning-effort edits for package (`start.sh`) runs. */
  trackSelectionIntent?: boolean;
  onChange: (target: RunTargetSelection) => void;
}) {
  const offered = offeredLaunchOptions(agent, target, model);
  if (offered.length === 0) return part !== "rest" && target.gateway && model?.efforts.length ? (
    <p className="font-mono text-xs text-faint">This harness cannot set reasoning effort on the selected route.</p>
  ) : null;
  const options = part
    ? offered.filter((option) => (option.name === EFFORT_OPTION) === (part === "effort"))
    : offered;
  return (
    <>
      {options.map((option) => (
        <LaunchOptionControl
          key={option.name}
          option={option}
          target={target}
          model={model}
          variant={variant}
          trackSelectionIntent={trackSelectionIntent}
          onChange={onChange}
        />
      ))}
    </>
  );
}

/** The typed value a `<select>` spelling stands for, or undefined for the default. */
function selectSpellingValue(
  option: LaunchOption,
  raw: string,
): LaunchOptionValue | undefined {
  if (raw === "") return undefined;
  if (option.kind === "bool") return raw === "true";
  if (option.kind === "int") return Number(raw);
  return raw;
}

/** The text a select option shows for one spelling. */
function selectOptionLabel(option: LaunchOption, choice: string): string {
  if (option.kind === "bool") return choice === "true" ? "on" : "off";
  if (option.catalogField === CATALOG_CONTEXT_WINDOWS) {
    return formatContextWindow(Number(choice));
  }
  return choice;
}

/** Render one launch option as a select when choices exist or an input otherwise. */
function LaunchOptionControl({
  option,
  target,
  model,
  variant,
  trackSelectionIntent,
  onChange,
}: {
  option: LaunchOption;
  target: RunTargetSelection;
  model?: AgentCatalogModel;
  variant: keyof typeof STYLES;
  trackSelectionIntent: boolean;
  onChange: (target: RunTargetSelection) => void;
}) {
  const classes = STYLES[variant];
  const label = option.name.replaceAll("_", " ");
  const ariaLabel = `${target.harness} ${label}`;
  const value = target.options?.[option.name];
  const fixed = fixedLaunchOptionValue(option, model);
  if (fixed !== undefined && value === fixed) return null;
  const fallback = launchOptionDefault(option, model);
  const fallbackLabel =
    option.catalogField === CATALOG_CONTEXT_WINDOWS && typeof fallback === "number"
      ? formatContextWindow(fallback)
      : fallback === undefined
        ? undefined
        : String(fallback);
  const defaultText = option.unset ?? (target.gateway
    ? "Harness default"
    : `${option.catalogField ? "model default" : "default"}${
        fallbackLabel === undefined ? "" : ` (${fallbackLabel})`
      }`);
  /** Apply or clear this option on the target selection. */
  const set = (next: LaunchOptionValue | undefined) => {
    const updated = withLaunchOption(target, option.name, next);
    onChange(
      trackSelectionIntent && option.name === EFFORT_OPTION
        ? withSelectedField(updated, "reasoning", next !== undefined && next !== "")
        : updated,
    );
  };
  const choices =
    option.kind === "bool" ? ["true", "false"] : launchOptionChoices(option, model);
  const required = launchOptionRequired(option, model);
  /** A catalog-bound value the refresh removed; kept so it can be seen and cleared. */
  const removed =
    (option.catalogField !== undefined ||
      fixed !== undefined ||
      (target.gateway && endpointPick(target))) &&
    value !== undefined &&
    !choices.includes(String(value))
      ? String(value)
      : null;
  if (
    (option.kind === "int" || option.kind === "str") &&
    choices.length === 0 &&
    removed === null
  ) {
    const isInt = option.kind === "int";
    return (
      <label className={classes.label}>
        {label}
        <input
          type={isInt ? "number" : "text"}
          {...(isInt ? { step: 1 } : {})}
          aria-label={ariaLabel}
          className={classes.control}
          value={
            isInt
              ? typeof value === "number"
                ? value
                : ""
              : typeof value === "string"
                ? value
                : ""
          }
          placeholder={defaultText}
          onChange={(event) => {
            const raw = event.target.value;
            set(raw === "" ? undefined : isInt ? Number(raw) : raw);
          }}
        />
      </label>
    );
  }
  return (
    <label className={classes.label}>
      {label}
      <select
        aria-label={ariaLabel}
        className={classes.control}
        value={value === undefined ? "" : String(value)}
        onChange={(event) => set(selectSpellingValue(option, event.target.value))}
      >
        {required ? <option value="" disabled>{`select ${label}`}</option> : <option value="">{defaultText}</option>}
        {/* A pick a catalog refresh removed stays shown, so the refusal names what is seen. */}
        {removed !== null ? (
          <option value={removed} disabled>
            {selectOptionLabel(option, removed)} (no longer offered)
          </option>
        ) : null}
        {choices.map((choice) => (
          <option key={choice} value={choice}>
            {selectOptionLabel(option, choice)}
          </option>
        ))}
      </select>
    </label>
  );
}
