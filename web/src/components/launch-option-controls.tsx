"use client";

import { useEffect } from "react";

import type {
  AgentCatalogModel,
  AgentRosterEntry,
  LaunchOption,
  LaunchOptionValue,
  RunTargetSelection,
} from "@/contracts";
import {
  launchOptionChoices,
  launchOptionDefault,
  launchOptionRequired,
  offeredLaunchOptions,
  withLaunchOption,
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
  onChange,
}: {
  agent: AgentRosterEntry;
  target: RunTargetSelection;
  model?: AgentCatalogModel;
  variant?: keyof typeof STYLES;
  onChange: (target: RunTargetSelection) => void;
}) {
  const options = offeredLaunchOptions(agent, target, model);
  if (options.length === 0) return target.gateway && model?.efforts.length ? (
    <p className="font-mono text-xs text-faint">This harness cannot set reasoning effort on the selected route.</p>
  ) : null;
  return (
    <>
      {options.map((option) => (
        <LaunchOptionControl
          key={option.name}
          option={option}
          target={target}
          model={model}
          variant={variant}
          onChange={onChange}
        />
      ))}
    </>
  );
}

function LaunchOptionControl({
  option,
  target,
  model,
  variant,
  onChange,
}: {
  option: LaunchOption;
  target: RunTargetSelection;
  model?: AgentCatalogModel;
  variant: keyof typeof STYLES;
  onChange: (target: RunTargetSelection) => void;
}) {
  const classes = STYLES[variant];
  const label = option.name.replaceAll("_", " ");
  const ariaLabel = `${target.harness} ${label}`;
  const value = target.options?.[option.name];
  const fallback = launchOptionDefault(option, model);
  const defaultText = target.gateway ? "Harness default" : `${option.catalogField ? "model default" : "default"}${
    fallback === undefined ? "" : ` (${String(fallback)})`
  }`;
  const set = (next: LaunchOptionValue | undefined) =>
    onChange(withLaunchOption(target, option.name, next));
  const choices =
    option.kind === "bool" ? ["true", "false"] : launchOptionChoices(option, model);
  const required = launchOptionRequired(option, model);
  const first = choices[0];
  // No default to fall back on (agy's base needs `--effort`): the first listed tier.
  useEffect(() => {
    if (required && value === undefined && first !== undefined) {
      onChange(withLaunchOption(target, option.name, first));
    }
  }, [required, value, first, onChange, target, option.name]);
  if (option.kind === "int" || option.kind === "str") {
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
        onChange={(event) => {
          const raw = event.target.value;
          set(raw === "" ? undefined : option.kind === "bool" ? raw === "true" : raw);
        }}
      >
        {required ? null : <option value="">{defaultText}</option>}
        {choices.map((choice) => (
          <option key={choice} value={choice}>
            {option.kind === "bool" ? (choice === "true" ? "on" : "off") : choice}
          </option>
        ))}
      </select>
    </label>
  );
}
