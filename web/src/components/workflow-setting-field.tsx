"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { pluginSettingsHref } from "@/app/(app)/settings/settings-sections";
import { credentialSummary, useRefinementCredentials } from "@/components/workflow-credential-field";
import { refusalOf } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  appCli,
  picksFor,
  refinementKeys,
  saveRefinementModel,
  type RefinementSetting,
  type SettingModel,
} from "@/data/refinement-client";

/** The types whose value is what a person typed. */
const TYPED: ReadonlySet<string> = new Set(["long_text", "text", "folders"]);
const OFF_TITLE = "Refinement is not switched on yet";

/** Where one setting is shown: the workflow's own, or a lane's. */
export interface SettingPlace {
  readonly workflowId: string;
  readonly userId: string;
  readonly workflowName: string;
  /** Undefined on the workflow's own settings. */
  readonly lane?: string;
  readonly owned: boolean;
  /** False while the refinement service is not switched on yet. */
  readonly serviceOn?: boolean;
}

/** Shared card save engine: debounced per-field ordered saves and one bottom status line. */
export interface SettingSaver {
  /** Queue one save of *field*; *wait* ms debounce (default 600; 0 for selects). */
  readonly save: (field: string, value: string, wait?: number, onSettled?: () => void) => void;
  /** Send *entries* immediately in order (such as CLI, then model, then effort). */
  readonly saveAll: (entries: readonly (readonly [string, string])[], onSettled?: () => void) => void;
  /** Record a field as having local unsaved edits (or clear it when settled). */
  readonly markDirty: (field: string, dirty: boolean) => void;
}

/** The label of a choice's value, or the value itself for one with no choice. */
export function choiceLabel(setting: RefinementSetting | undefined, value: unknown): string {
  return setting?.choices.find((choice) => choice.value === value)?.label ?? String(value ?? "");
}

/** A setting as words, for one that takes no control here. */
function valueText(setting: RefinementSetting, text: string | null): string {
  if (setting.withheld !== null) return "Set";
  if (TYPED.has(setting.type)) {
    if (text !== null) return text;
    if (!setting.set) return "Not set";
    return setting.inheritedFrom === "default" ? "Default" : "Set";
  }
  if (setting.type === "choice") return choiceLabel(setting, setting.value);
  // A type this page doesn't know shows what it can read as words, and nothing else.
  return ["string", "number", "boolean"].includes(typeof setting.value) ? String(setting.value) : "";
}

/** Rows to give a multiline setting box, matching dev's card. */
function textareaRows(setting: RefinementSetting): number {
  if (setting.name === "brief") return 9;
  return setting.type === "folders" ? 2 : 3;
}

/** One option list in a select; before switch-on the list opens and every other choice is disabled. */
function SelectOptions({ options, value, serviceOn }: {
  options: readonly (readonly [string, string])[];
  value: string;
  serviceOn: boolean;
}) {
  const kept = value && !options.some(([optionValue]) => optionValue === value) ? [[value, value] as const] : [];
  return (
    <>
      {[...kept, ...options].map(([optionValue, optionLabel]) => (
        <option key={optionValue} value={optionValue} disabled={!serviceOn && optionValue !== value}>
          {optionLabel}
        </option>
      ))}
    </>
  );
}

/** One setting row: label, control (or read-only text), and help text always visible underneath. */
export function SettingRow({ setting, inherited, place, saver }: {
  setting: RefinementSetting;
  /** The workflow's record of the same setting, on a lane. */
  inherited?: RefinementSetting;
  place: SettingPlace;
  saver: SettingSaver;
}) {
  const { workflowName, lane, owned, serviceOn = true } = place;
  const [draft, setDraft] = useState<string | null>(null);

  const own = setting.inheritedFrom === (lane ? "lane" : "workflow");
  const controlled = owned && ["choice", "number", ...TYPED].includes(setting.type);
  const text = own ? setting.text : (inherited?.text ?? setting.text);

  let control;
  if (!controlled) {
    control = <p className="break-words whitespace-pre-wrap text-[12px]">{valueText(setting, text)}</p>;
  } else if (setting.type === "choice") {
    const saved = lane && !own ? "" : String(setting.value ?? "");
    const shown = draft ?? saved;
    const options: (readonly [string, string])[] = [
      ...(lane ? [["", `Same as ${workflowName}: ${choiceLabel(setting, (inherited ?? setting).value)}`] as const] : []),
      ...setting.choices.map((choice) => [choice.value, choice.label] as const),
    ];
    control = (
      <select
        className="input max-w-full text-[12px]"
        aria-label={setting.label}
        title={serviceOn ? undefined : OFF_TITLE}
        value={shown}
        onChange={(event) => {
          if (!serviceOn) return;
          const next = event.target.value;
          setDraft(next);
          saver.save(setting.name, next, 0, () => setDraft((now) => (now === next ? null : now)));
        }}
      >
        <SelectOptions options={options} value={shown} serviceOn={serviceOn} />
      </select>
    );
  } else {
    const number = setting.type === "number";
    const isBrief = setting.name === "brief";
    let saved: string;
    let placeholder: string;
    if (lane) {
      saved = own ? (number ? String(setting.value ?? "") : (setting.text ?? "")) : "";
      if (number) placeholder = `Same as ${workflowName}: ${String((inherited ?? setting).value ?? "")}`;
      else if (isBrief) placeholder = inherited?.text ?? setting.defaultText ?? "Default";
      else placeholder = `Same as ${workflowName}: ${inherited?.text || "none"}`;
    } else if (number) {
      saved = String(setting.value ?? "");
      placeholder = setting.placeholder ?? "";
    } else if (isBrief) {
      saved = own ? (setting.text ?? "") : (setting.defaultText ?? "");
      placeholder = setting.defaultText !== null || own ? (setting.placeholder ?? "") : "Default";
    } else {
      saved = own ? (setting.text ?? "") : "";
      placeholder = setting.placeholder ?? "";
    }

    const onTyped = (next: string) => {
      if (!serviceOn) return;
      setDraft(next);
      saver.markDirty(setting.name, true);
      saver.save(setting.name, next, 600, () => setDraft((now) => (now === next ? null : now)));
    };

    if (setting.withheld !== null && draft === null) {
      control = (
        <div className="flex flex-wrap items-center gap-2 text-[12px]">
          <span>Set</span>
          <span className="text-muted">{setting.withheld}</span>
          {serviceOn ? (
            <button type="button" className="button-secondary" onClick={() => setDraft("")}>
              Replace
            </button>
          ) : null}
        </div>
      );
    } else if (number || setting.type === "text") {
      control = (
        <input
          className="input w-full font-mono text-[12px]"
          aria-label={setting.label}
          autoComplete="off"
          spellCheck={false}
          inputMode={number ? "numeric" : undefined}
          readOnly={!serviceOn}
          title={serviceOn ? undefined : OFF_TITLE}
          value={draft ?? saved}
          placeholder={placeholder}
          onChange={(event) => onTyped(event.target.value)}
        />
      );
    } else {
      control = (
        <textarea
          className="input w-full text-[12px]"
          aria-label={setting.label}
          rows={textareaRows(setting)}
          readOnly={!serviceOn}
          title={serviceOn ? undefined : OFF_TITLE}
          value={draft ?? saved}
          placeholder={placeholder}
          onChange={(event) => onTyped(event.target.value)}
        />
      );
    }
  }

  return (
    <div role="group" aria-label={setting.label} className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
      <span className="self-start text-[12px] text-muted">{setting.label}</span>
      <div className="min-w-0 space-y-1">
        {control}
        {setting.help ? <p className="text-[11px] text-muted">{setting.help}</p> : null}
      </div>
    </div>
  );
}

/** Unique effort names across every CLI's model list, in the order encountered. */
function allEfforts(cliRecord: RefinementSetting): string[] {
  const seen = new Set<string>();
  for (const choice of cliRecord.choices) {
    for (const model of choice.models ?? []) {
      for (const effort of model.efforts) seen.add(effort);
    }
  }
  return [...seen];
}

/** Models listed for *cli* on the CLI record. */
function modelsOf(cliRecord: RefinementSetting, cli: string): readonly SettingModel[] {
  return cliRecord.choices.find((choice) => choice.value === cli)?.models ?? [];
}

/** Efforts listed for *model* under *cli* on the CLI record. */
function effortsOf(cliRecord: RefinementSetting, cli: string, model: string): readonly string[] {
  return modelsOf(cliRecord, cli).find((each) => each.value === model)?.efforts ?? [];
}

/** Three plain lists (`Agent CLI`, `Model`, `Effort`), credentials summary + Plugins link, and `Your models`. */
export function AgentSettingsRows({ cliRecord, modelRecord, effortRecord, wfCli, wfModel, wfEffort, place, saver }: {
  cliRecord: RefinementSetting;
  modelRecord: RefinementSetting;
  effortRecord: RefinementSetting;
  wfCli?: RefinementSetting;
  wfModel?: RefinementSetting;
  wfEffort?: RefinementSetting;
  place: SettingPlace;
  saver: SettingSaver;
}) {
  const { workflowId, userId, workflowName, lane, owned, serviceOn = true } = place;
  const allDefault =
    cliRecord.inheritedFrom === "default" &&
    modelRecord.inheritedFrom === "default" &&
    effortRecord.inheritedFrom === "default";
  const credentials = useRefinementCredentials(userId, workflowId, lane, owned && serviceOn);
  const [local, setLocal] = useState<{ cli?: string; model?: string; effort?: string }>({});
  const correctedRef = useRef<string | null>(null);

  const [pluginPick] = allDefault && owned && serviceOn ? picksFor(credentials.data, "workflow-refinement", "builder") : [];
  const matchedPluginCli = pluginPick
    ? cliRecord.choices.find((choice) => appCli(choice.value) === pluginPick.agent.cli)
    : undefined;
  const usingPluginsAgent = Boolean(matchedPluginCli && pluginPick);

  const wfCliVal = usingPluginsAgent
    ? matchedPluginCli!.value
    : String((wfCli ?? cliRecord).value ?? "");
  const wfModelVal = usingPluginsAgent
    ? (pluginPick!.agent.model || modelsOf(cliRecord, wfCliVal)[0]?.value || "")
    : String((wfModel ?? modelRecord).value ?? "");
  const wfEffortVal = usingPluginsAgent
    ? pluginPick!.agent.effort
    : String((wfEffort ?? effortRecord).value ?? "");

  const ownCli = cliRecord.inheritedFrom === "lane";
  const ownModel = modelRecord.inheritedFrom === "lane";
  const ownEffort = effortRecord.inheritedFrom === "lane";

  const cliShown = local.cli ?? (lane ? (ownCli ? String(cliRecord.value ?? "") : "") : wfCliVal);
  const effectiveCli = cliShown || wfCliVal;
  const modelShown = local.model ?? (lane ? (ownModel ? String(modelRecord.value ?? "") : "") : wfModelVal);
  const effectiveModel = modelShown || wfModelVal;
  const effortShown = local.effort ?? (lane ? (ownEffort ? String(effortRecord.value ?? "") : "") : wfEffortVal);
  const effectiveEffort = effortShown || wfEffortVal;

  // Correct a model that the record's own choices list only under another CLI (owner + savable only).
  useEffect(() => {
    if (!owned || !serviceOn || allDefault) return;
    if (!effectiveModel) return;
    const inCurrent = modelsOf(cliRecord, effectiveCli).some((each) => each.value === effectiveModel);
    const inOther = cliRecord.choices.some(
      (choice) => choice.value !== effectiveCli && (choice.models ?? []).some((each) => each.value === effectiveModel),
    );
    if (inCurrent || !inOther) return;
    const key = `${workflowId}|${lane ?? ""}|${effectiveCli}|${effectiveModel}`;
    if (correctedRef.current === key) return;
    correctedRef.current = key;
    const first = modelsOf(cliRecord, effectiveCli)[0]?.value ?? "";
    const takes = effortsOf(cliRecord, effectiveCli, first);
    const nextEffort = !effortShown || takes.includes(effectiveEffort) ? effortShown : "";
    const entries: (readonly [string, string])[] = nextEffort !== effortShown
      ? [["model", first], ["effort", nextEffort]]
      : [["model", first]];
    saver.saveAll(entries);
  }, [owned, serviceOn, allDefault, effectiveCli, effectiveModel, effectiveEffort, effortShown, cliRecord, workflowId, lane, saver]);

  // Wait for the Plugins pick when nothing is saved, so Claude doesn't flash before a Codex pick.
  if (owned && serviceOn && allDefault && !credentials.isFetched) {
    return <p role="status" className="py-2.5 font-mono text-[11px] text-faint">Loading agent…</p>;
  }

  const cliModels = modelsOf(cliRecord, effectiveCli);
  const modelEfforts = effortsOf(cliRecord, effectiveCli, effectiveModel);
  const cliOptions: (readonly [string, string])[] = [
    ...(lane ? [["", `Same as ${workflowName}: ${choiceLabel(cliRecord, wfCliVal)}`] as const] : []),
    ...cliRecord.choices.map((choice) => [choice.value, choice.label] as const),
  ];
  const modelOptions: (readonly [string, string])[] = [
    ...(lane ? [["", `Same as ${workflowName}: ${wfModelVal}`] as const] : []),
    ...cliModels.map((model) => [model.value, model.value] as const),
  ];
  const emptyEffortLabel = lane
    ? `Same as ${workflowName}: ${wfEffortVal || "the CLI's own default"}`
    : "The CLI's own default";
  const effortOptions: (readonly [string, string])[] = [
    ["", emptyEffortLabel],
    ...modelEfforts.map((effort) => [effort, effort] as const),
  ];

  const onCliChange = (nextCli: string) => {
    if (!serviceOn) return;
    const nextEffCli = nextCli || wfCliVal;
    const firstModel = lane && !nextCli ? "" : (modelsOf(cliRecord, nextEffCli)[0]?.value ?? "");
    setLocal({ cli: nextCli, model: firstModel, effort: "" });
    saver.saveAll([["cli", nextCli], ["model", firstModel], ["effort", ""]], () =>
      setLocal((was) => (was.cli === nextCli && was.model === firstModel && was.effort === "" ? {} : was)),
    );
  };

  const onModelChange = (nextModel: string) => {
    if (!serviceOn) return;
    const nextEffModel = nextModel || wfModelVal;
    const takes = effortsOf(cliRecord, effectiveCli, nextEffModel);
    const keepEffort = !effortShown || takes.includes(effortShown);
    const nextEffort = keepEffort ? effortShown : "";
    setLocal((was) => ({ ...was, model: nextModel, ...(keepEffort ? {} : { effort: "" }) }));
    saver.saveAll(keepEffort ? [["model", nextModel]] : [["model", nextModel], ["effort", nextEffort]], () =>
      setLocal((was) => {
        const next = { ...was };
        if (next.model === nextModel) delete next.model;
        if (!keepEffort && next.effort === "") delete next.effort;
        return next;
      }),
    );
  };

  const onEffortChange = (nextEffort: string) => {
    if (!serviceOn) return;
    setLocal((was) => ({ ...was, effort: nextEffort }));
    saver.save("effort", nextEffort, 0, () =>
      setLocal((was) => {
        if (was.effort !== nextEffort) return was;
        const next = { ...was };
        delete next.effort;
        return next;
      }),
    );
  };

  const effectiveCliLabel = choiceLabel(cliRecord, effectiveCli);
  const credAbsent = credentials.error instanceof DatasetRequestError && credentials.error.status === 404;
  const summary = owned && serviceOn
    ? credentialSummary(credentials.data, { serviceCli: effectiveCli, cliName: effectiveCliLabel, lane: lane ?? "", workflowName })
    : null;

  return (
    <>
      <div role="group" aria-label={cliRecord.label} className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
        <span className="self-start text-[12px] text-muted">{cliRecord.label}</span>
        <div className="min-w-0 space-y-1">
          {owned ? (
            <select
              className="input max-w-full text-[12px]"
              aria-label={cliRecord.label}
              title={serviceOn ? undefined : OFF_TITLE}
              value={cliShown}
              onChange={(event) => onCliChange(event.target.value)}
            >
              <SelectOptions options={cliOptions} value={cliShown} serviceOn={serviceOn} />
            </select>
          ) : (
            <p className="break-words text-[12px]">{choiceLabel(cliRecord, effectiveCli)}</p>
          )}
          {cliRecord.help ? <p className="text-[11px] text-muted">{cliRecord.help}</p> : null}
        </div>
      </div>

      <div role="group" aria-label={modelRecord.label} className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
        <span className="self-start text-[12px] text-muted">{modelRecord.label}</span>
        <div className="min-w-0 space-y-1">
          {owned ? (
            <select
              className="input max-w-full text-[12px]"
              aria-label={modelRecord.label}
              title={serviceOn ? undefined : OFF_TITLE}
              value={modelShown}
              onChange={(event) => onModelChange(event.target.value)}
            >
              <SelectOptions options={modelOptions} value={modelShown} serviceOn={serviceOn} />
            </select>
          ) : (
            <p className="break-words text-[12px]">{effectiveModel}</p>
          )}
          {modelRecord.help ? <p className="text-[11px] text-muted">{modelRecord.help}</p> : null}
        </div>
      </div>

      <div role="group" aria-label={effortRecord.label} className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
        <span className="self-start text-[12px] text-muted">{effortRecord.label}</span>
        <div className="min-w-0 space-y-1">
          {owned ? (
            <select
              className="input max-w-full text-[12px]"
              aria-label={effortRecord.label}
              title={serviceOn ? undefined : OFF_TITLE}
              value={effortShown}
              onChange={(event) => onEffortChange(event.target.value)}
            >
              <SelectOptions options={effortOptions} value={effortShown} serviceOn={serviceOn} />
            </select>
          ) : (
            <p className="break-words text-[12px]">{effectiveEffort || "The CLI's own default"}</p>
          )}
          {effortRecord.help ? <p className="text-[11px] text-muted">{effortRecord.help}</p> : null}
          {owned ? (
            <div className="space-y-0.5 pt-1 text-[11px]">
              {serviceOn && credentials.isError && !credAbsent ? (
                <p role="alert" className="flex flex-wrap items-center gap-2 text-err">
                  Could not load your sign-ins and keys.
                  <button type="button" className="button-secondary" onClick={() => void credentials.refetch()}>
                    Retry
                  </button>
                </p>
              ) : null}
              {summary ? (
                <p className={summary.problem ? "text-warn" : "text-muted"}>{summary.text}</p>
              ) : null}
              <p className="text-muted">
                {usingPluginsAgent ? "Agent picked in " : "Keys, sign-ins and proxies are picked in "}
                <Link href={pluginSettingsHref("workflow-refinement")} className="underline">
                  Settings, Plugins, Workflow refinement
                </Link>
                .
              </p>
            </div>
          ) : null}
        </div>
      </div>

      {owned && !lane ? (
        <YourModelsRow
          workflowId={workflowId}
          userId={userId}
          cli={effectiveCli}
          cliLabel={effectiveCliLabel}
          models={cliModels}
          efforts={allEfforts(cliRecord)}
          serviceOn={serviceOn}
        />
      ) : null}
    </>
  );
}

/** Workspace-wide custom models for the chosen CLI, shown on the workflow card for its owner. */
function YourModelsRow({ workflowId, userId, cli, cliLabel, models, efforts, serviceOn }: {
  workflowId: string;
  userId: string;
  cli: string;
  cliLabel: string;
  models: readonly SettingModel[];
  efforts: readonly string[];
  serviceOn: boolean;
}) {
  const client = useQueryClient();
  const [name, setName] = useState("");
  const [checked, setChecked] = useState<ReadonlySet<string>>(new Set());
  const change = useMutation({
    mutationFn: (body: { cli: string; model: string; efforts?: readonly string[]; remove?: boolean }) =>
      saveRefinementModel(workflowId, body),
    onSuccess: (_data, variables) => {
      if (!variables.remove) {
        setName("");
        setChecked(new Set());
      }
      return client.invalidateQueries({ queryKey: refinementKeys.settings(userId, workflowId) });
    },
  });
  const added = models.filter((model) => model.added);
  const toggleEffort = (effort: string) => {
    setChecked((was) => {
      const next = new Set(was);
      if (next.has(effort)) next.delete(effort);
      else next.add(effort);
      return next;
    });
  };
  return (
    <div role="group" aria-label="Your models" className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
      <span className="self-start text-[12px] text-muted">Your models</span>
      <div className="min-w-0 space-y-2">
        {added.length > 0 ? (
          <div className="flex flex-wrap gap-1.5">
            {added.map((model) => (
              <span key={model.value} className="inline-flex items-center gap-1 rounded border border-border bg-elev px-2 py-0.5 font-mono text-[11px]">
                <span>{model.efforts.length ? `${model.value} (${model.efforts.join(", ")})` : model.value}</span>
                <button
                  type="button"
                  className="text-muted hover:text-ink"
                  title={serviceOn ? `Take ${model.value} off ${cliLabel}'s list` : OFF_TITLE}
                  disabled={!serviceOn || change.isPending}
                  onClick={() => change.mutate({ cli, model: model.value, remove: true })}
                >
                  ×
                </button>
              </span>
            ))}
          </div>
        ) : null}
        <div className="flex flex-wrap items-center gap-2">
          <input
            className="input min-w-[12rem] flex-1 font-mono text-[12px]"
            aria-label="Custom model name"
            placeholder="model, as the CLI takes it"
            autoComplete="off"
            spellCheck={false}
            readOnly={!serviceOn}
            title={serviceOn ? undefined : OFF_TITLE}
            value={name}
            onChange={(event) => {
              if (!serviceOn) return;
              setName(event.target.value);
              if (change.isError) change.reset();
            }}
          />
          {efforts.map((effort) => (
            <label key={effort} className="inline-flex items-center gap-1 text-[11.5px] text-muted">
              <input
                type="checkbox"
                value={effort}
                disabled={!serviceOn || change.isPending}
                checked={checked.has(effort)}
                onChange={() => toggleEffort(effort)}
              />
              <span>{effort}</span>
            </label>
          ))}
          <button
            type="button"
            className="button-secondary"
            disabled={!serviceOn || change.isPending}
            title={serviceOn ? undefined : OFF_TITLE}
            onClick={() => change.mutate({ cli, model: name, efforts: efforts.filter((effort) => checked.has(effort)) })}
          >
            Add to {cliLabel}
          </button>
        </div>
        {change.isError ? (
          <p role="alert" className="text-[11.5px] text-err">
            Could not change the model list: {refusalOf(change.error)}
          </p>
        ) : null}
        <p className="text-[11px] text-muted">
          Add a model to the chosen CLI&apos;s list, with the efforts it takes (none: the name already says it, as agy&apos;s do). Every workflow&apos;s lists show it.
        </p>
      </div>
    </div>
  );
}
