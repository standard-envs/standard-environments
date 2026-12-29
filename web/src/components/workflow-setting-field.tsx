"use client";

import { useIsMutating, useQueryClient, type QueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";

import { workflowSettingsHref } from "@/app/(app)/tasks/workflows/workflow-addresses";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { LoopModelCombobox } from "@/components/loop-model-combobox";

import { agentText, AgentSettingField, type AgentDraft } from "@/components/workflow-agent-field";
import {
  refinementRoles,
  useRefinementCredentials,
  WorkflowCredentialField,
  WorkflowCredentialSummary,
} from "@/components/workflow-credential-field";
import { effortChoicesOf, YourModelsRow } from "@/components/workflow-models-row";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  appCli,
  picksFor,
  refinementKeys,
  type saveRefinementCredential,
  type AgentPick,
  type RefinementSetting,
  type SettingModel,
  type StagedLeft,
} from "@/data/refinement-client";
import { traceKeys } from "@/data/traces-client";
import { onAccountChange } from "@/lib/early-mint";
import { useIdentity } from "@/lib/identity";
import * as identityStore from "@/lib/identity-store";
import { isViewerClientRetired } from "@/lib/viewer-cache";
import { keyRefusal } from "@/lib/zero-revocation-gate";

/** Return HTTP status when *error* is an explicit 401/403/404 access refusal, else null. */
export function accessErrorStatus(error: unknown): 401 | 403 | 404 | null {
  if (!(error instanceof DatasetRequestError)) return null;
  return error.status === 401 || error.status === 403 || error.status === 404 ? error.status : null;
}

/** Return a callback checking that *userId* still holds an active, unrefused view of *workflowId*. */
export function useActiveFolderViewer(userId: string, workflowId: string, client?: QueryClient): () => boolean {
  const activeClient = useQueryClient();
  const queryClient = client ?? activeClient;
  const { isDevelopment } = useIdentity();
  const initialDevUserRef = useRef(isDevelopment ? identityStore.getSnapshot().userId : null);
  const accountChangedRef = useRef(false);
  useEffect(() => onAccountChange(() => { accountChangedRef.current = true; }), []);
  return useCallback(() => {
    if (isViewerClientRetired(queryClient) || accountChangedRef.current) return false;
    if (isDevelopment && identityStore.getSnapshot().userId !== initialDevUserRef.current) return false;
    const folderKey = traceKeys.folder(userId, workflowId);
    if (keyRefusal(queryClient, folderKey)) return false;
    return accessErrorStatus(queryClient.getQueryState(folderKey)?.error) === null;
  }, [isDevelopment, queryClient, userId, workflowId]);
}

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
  /** False when the refinement service is not switched on yet. */
  readonly serviceOn?: boolean;
  /** True when the owner may edit (live when serviceOn, staged while off). */
  readonly canEdit?: boolean;
  /** `"summary"` on mounted workflow/lane pages; `"edit"` (default) on standalone `/settings`. */
  readonly credentialMode?: "edit" | "summary";
}

/** Effective CLI and model an agent batch targets, checked against pending parent batches. */
export interface AgentTarget {
  readonly cli: string;
  readonly model?: string;
}

/** Local optimistic selections for the split agent selects while writes are in flight. */
export interface LocalAgent {
  readonly cli?: string;
  readonly model?: string;
  readonly effort?: string;
}

export type RoleWrite = Parameters<typeof saveRefinementCredential>[2];

/** Shared card save engine: debounced per-field saves, unified agent coordinator and one bottom status line. */
export interface SettingSaver {
  /** Queue one save of *field*; *wait* ms debounce (default 600; 0 for selects). */
  readonly save: (
    field: string,
    value: string | AgentPick,
    wait?: number,
    onSettled?: (ok: boolean) => void,
  ) => void;
  /** Save one role’s credential on the agent queue. */
  readonly saveRole: (role: string, choice: RoleWrite) => Promise<void>;
  /** Dispatch one agent change on the shared scope coordinator, checking *expected* against pending parents. */
  readonly saveAgent: (
    entries: readonly (readonly [string, string | RoleWrite])[],
    expected: AgentTarget,
  ) => void;
  /** Current shared agent queue state for this scope across remounts. */
  readonly agentState: () => {
    readonly hasPendingParent: boolean;
    readonly suppressedRepair: boolean;
    readonly pendingAgent: LocalAgent;
  };
  /** Record a field as having local unsaved edits (or clear it when settled or discarded). */
  readonly markDirty: (field: string, dirty: boolean, owner?: object) => void;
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
  if (setting.type === "agent") return agentText(setting, setting.value as AgentPick);
  // A type this page doesn't know shows what it can read as words, and nothing else.
  return ["string", "number", "boolean"].includes(typeof setting.value) ? String(setting.value) : "";
}

/** Rows to give a multiline setting box, matching dev's card. */
function textareaRows(setting: RefinementSetting): number {
  if (setting.name === "brief") return 9;
  return setting.type === "folders" ? 2 : 3;
}

/** One option list in a select, keeping any saved value the list lacks so it is never lost. */
function SelectOptions({ options, value, lockOthers = false }: {
  options: readonly (readonly [string, string])[];
  value: string;
  lockOthers?: boolean;
}) {
  const kept = value && !options.some(([optionValue]) => optionValue === value) ? [[value, value] as const] : [];
  return (
    <>
      {[...kept, ...options].map(([optionValue, optionLabel]) => (
        <option key={optionValue} value={optionValue} disabled={lockOthers && optionValue !== value}>
          {optionLabel}
        </option>
      ))}
    </>
  );
}

/** Show the count after clearing. Older records establish it only for an already inherited or default value. */
function numberPlaceholder(
  setting: RefinementSetting,
  inherited: RefinementSetting | undefined,
  lane: string | undefined,
  workflowName: string,
): string {
  const alreadyInherited = setting.inheritedFrom === "default" || (lane && setting.inheritedFrom === "workflow");
  const count = setting.clearedValue ?? (alreadyInherited ? setting.value : undefined);
  if (!Number.isSafeInteger(count)) return "";
  if (!lane || !inherited) return String(count);
  return count === inherited.value ? `Same as ${workflowName}: ${count}` : `${count} (default)`;
}

/** Inline or card-level notice for one staged setting the service has not taken yet. */
export function StagedLeftNotice({ item, label, clearing, error, onClear }: {
  item: StagedLeft;
  /** Optional scope/field prefix when rendered outside a specific setting row. */
  label?: string;
  clearing: boolean;
  error?: string;
  onClear: () => void;
}) {
  const prefix = label ? `${label}: ` : "";
  const refused = item.reason !== null;
  const message = refused
    ? `${prefix}Staged value "${item.value}" was refused: ${item.reason}`
    : `${prefix}Staged value "${item.value}" is waiting to be applied.`;
  return (
    <div className="space-y-1">
      <div
        role={refused ? "alert" : "status"}
        className={`flex flex-wrap items-center gap-2 text-[11.5px] ${refused ? "text-err" : "text-warn"}`}
      >
        <span className="min-w-0 break-words"><CreditRefusalText text={message} /></span>
        <button type="button" className="button-secondary" disabled={clearing} onClick={onClear}>
          {clearing ? "Clearing…" : "Clear"}
        </button>
      </div>
      {error ? <p role="alert" className="text-[11.5px] text-err">{error}</p> : null}
    </div>
  );
}

/** One setting row: label, control (or read-only text), and help text always visible underneath. */
export function SettingRow({ setting, inherited, place, saver, stagedLeft, clearingStaged = false, stagedClearError, onClearStaged }: {
  setting: RefinementSetting;
  /** The workflow's record of the same setting, on a lane. */
  inherited?: RefinementSetting;
  place: SettingPlace;
  saver: SettingSaver;
  /** Unapplied or refused staged setting matching this field, when serviceOn. */
  stagedLeft?: StagedLeft;
  clearingStaged?: boolean;
  stagedClearError?: string;
  onClearStaged?: (item: StagedLeft) => void;
}) {
  const { workflowName, lane, owned } = place;
  const serviceOn = place.serviceOn ?? true;
  const canEdit = place.canEdit ?? (owned && serviceOn);
  const [draft, setDraft] = useState<string | AgentDraft | null>(null);
  const draftOwnerRef = useRef<object>({});
  const agentDirtyRef = useRef(false);
  useEffect(() => () => {
    if (agentDirtyRef.current) {
      agentDirtyRef.current = false;
      saver.markDirty(setting.name, false, draftOwnerRef.current);
    }
  }, [saver, setting.name]);
  const own = setting.inheritedFrom === (lane ? "lane" : "workflow");
  const controlled = owned && ["agent", "choice", "number", ...TYPED].includes(setting.type);
  const text = own ? setting.text : (inherited?.text ?? setting.text);

  let control;
  if (!controlled) {
    control = <p className="break-words whitespace-pre-wrap text-[12px]">{valueText(setting, text)}</p>;
  } else if (setting.type === "agent") {
    control = !serviceOn ? (
      <p title={OFF_TITLE} className="break-words text-[12px]">{valueText(setting, text)}</p>
    ) : (
      <AgentSettingField
        setting={setting}
        draft={draft as AgentDraft | null}
        onDraft={(next) => {
          setDraft(next);
          agentDirtyRef.current = next !== null;
          saver.markDirty(setting.name, next !== null, draftOwnerRef.current);
        }}
        onPick={(pick) => {
          setDraft(pick);
          agentDirtyRef.current = false;
          saver.markDirty(setting.name, false, draftOwnerRef.current);
          // Review (PR 4845, keep refused pick): typed boxes keep refused text, but selects and AgentSettingField
          // (workflow-agent-field.tsx) revert to server state on refusal so the owner can re-select the refused
          // option to retry while the bottom alert reports the error.
          saver.save(setting.name, pick, 0, () => setDraft((now) => (now === pick ? null : now)));
        }}
      />
    );
  } else if (setting.type === "choice") {
    const saved = lane && !own ? "" : String(setting.value ?? "");
    const shown = (draft as string | null) ?? saved;
    const options: (readonly [string, string])[] = [
      ...(lane ? [["", `Same as ${workflowName}: ${choiceLabel(setting, (inherited ?? setting).value)}`] as const] : []),
      ...setting.choices.map((choice) => [choice.value, choice.label] as const),
    ];
    control = (
      <select
        className="input max-w-full text-[12px]"
        aria-label={setting.label}
        title={canEdit ? undefined : OFF_TITLE}
        value={shown}
        onChange={(event) => {
          if (!canEdit) return;
          const next = event.target.value;
          setDraft(next);
          saver.save(setting.name, next, 0, () => setDraft((now) => (now === next ? null : now)));
        }}
      >
        <SelectOptions options={options} value={shown} lockOthers={!canEdit} />
      </select>
    );
  } else {
    const number = setting.type === "number";
    const isBrief = setting.name === "brief";
    const typed = draft as string | null;
    let saved: string;
    let placeholder: string;
    if (lane) {
      if (own) {
        saved = number ? String(setting.value ?? "") : (setting.text ?? "");
      } else {
        saved = "";
      }
      if (number) placeholder = numberPlaceholder(setting, inherited, lane, workflowName);
      else if (isBrief) placeholder = inherited?.text ?? setting.defaultText ?? "Default";
      else placeholder = `Same as ${workflowName}: ${inherited?.text || "none"}`;
    } else if (number) {
      saved = setting.value !== null && setting.value !== undefined ? String(setting.value) : "";
      placeholder = numberPlaceholder(setting, inherited, lane, workflowName);
    } else if (isBrief) {
      saved = own ? (setting.text ?? "") : (setting.defaultText ?? "");
      placeholder =
        !serviceOn && !own && setting.defaultText === null
          ? "Default"
          : (setting.placeholder ?? (setting.defaultText === null && !own ? "Default" : ""));
    } else {
      saved = own ? (setting.text ?? "") : "";
      placeholder = setting.placeholder ?? "";
    }

    /** Debounce and queue a typed edit on this field. */
    const onTyped = (next: string) => {
      if (!canEdit) return;
      setDraft(next);
      saver.markDirty(setting.name, true);
      saver.save(setting.name, next, 600, (ok) => {
        if (ok) setDraft((now) => (now === next ? null : now));
      });
    };

    if (setting.withheld !== null && typed === null) {
      control = (
        <div className="flex flex-wrap items-center gap-2 text-[12px]">
          <span>Set</span>
          <span className="text-muted">{setting.withheld}</span>
          {canEdit ? (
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
          readOnly={!canEdit}
          title={canEdit ? undefined : OFF_TITLE}
          // Text, not a number box, which empties itself on a slip and would clear the setting.
          inputMode={number ? "numeric" : undefined}
          value={typed ?? saved}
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
          readOnly={!canEdit}
          title={canEdit ? undefined : OFF_TITLE}
          value={typed ?? saved}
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
        {stagedLeft && onClearStaged ? (
          <StagedLeftNotice
            item={stagedLeft}
            clearing={clearingStaged}
            error={stagedClearError}
            onClear={() => onClearStaged(stagedLeft)}
          />
        ) : null}
        {canEdit && controlled && own && (setting.type === "agent" || (setting.withheld !== null && TYPED.has(setting.type))) ? (
          <button
            type="button"
            className="button-secondary"
            onClick={() => {
              setDraft(null);
              agentDirtyRef.current = false;
              saver.markDirty(setting.name, false, setting.type === "agent" ? draftOwnerRef.current : undefined);
              saver.save(setting.name, "", 0);
            }}
          >
            {lane ? "Use the workflow's" : "Use the default"}
          </button>
        ) : null}
        {setting.help ? <p className="text-[11px] text-muted">{setting.help}</p> : null}
      </div>
    </div>
  );
}

/** Models listed for *cli* on the CLI record. */
function modelsOf(cliRecord: RefinementSetting, cli: string): readonly SettingModel[] {
  return cliRecord.choices.find((choice) => choice.value === cli)?.models ?? [];
}

/** Efforts listed for *model* under *cli* on the CLI record. */
function effortsOf(cliRecord: RefinementSetting, cli: string, model: string): readonly string[] {
  return modelsOf(cliRecord, cli).find((each) => each.value === model)?.efforts ?? [];
}

/** Edit the linked agent settings and the credentials for this workflow or lane. */
export function AgentSettingsRows({ cliRecord, modelRecord, effortRecord, wfCli, wfModel, wfEffort, serviceEfforts, place, saver, claimOpeningRepair, onAccessLost, canKeepWriting, scopeManaged, stagedLeftByField, clearingStagedKeys, clearStagedErrors, onClearStaged }: {
  cliRecord: RefinementSetting;
  modelRecord: RefinementSetting;
  effortRecord: RefinementSetting;
  wfCli?: RefinementSetting;
  wfModel?: RefinementSetting;
  wfEffort?: RefinementSetting;
  serviceEfforts?: readonly string[] | null;
  place: SettingPlace;
  saver: SettingSaver;
  claimOpeningRepair: () => boolean;
  onAccessLost?: (error: DatasetRequestError) => void;
  canKeepWriting?: () => boolean;
  scopeManaged?: boolean;
  stagedLeftByField?: Readonly<Record<string, StagedLeft>>;
  clearingStagedKeys?: ReadonlySet<string>;
  clearStagedErrors?: Readonly<Record<string, string>>;
  onClearStaged?: (item: StagedLeft) => void;
}) {
  const { workflowId, userId, workflowName, lane, owned } = place;
  const serviceOn = place.serviceOn ?? true;
  const canEdit = place.canEdit ?? (owned && serviceOn);
  const allDefault =
    cliRecord.inheritedFrom === "default" &&
    modelRecord.inheritedFrom === "default" &&
    effortRecord.inheritedFrom === "default";

  const ownCli = cliRecord.inheritedFrom === "lane";
  const ownModel = modelRecord.inheritedFrom === "lane";
  const ownEffort = effortRecord.inheritedFrom === "lane";
  const { pendingAgent } = saver.agentState();
  const changingRole = useIsMutating({ mutationKey: refinementKeys.credentials(userId, workflowId) });
  const custom = useRef<HTMLDetailsElement>(null);

  const baseWfCli = String((wfCli ?? cliRecord).value ?? "");
  const laneCli = ownCli ? String(cliRecord.value ?? "") : "";
  const queriedCli = (pendingAgent.cli ?? (lane ? laneCli : baseWfCli)) || baseWfCli;
  const asked = canEdit && (allDefault || appCli(queriedCli) !== undefined);
  const credentials = useRefinementCredentials(userId, workflowId, lane, asked);

  const [pluginPick] = canEdit && allDefault ? picksFor(credentials.data, "workflow-refinement", "builder") : [];
  const matchedPluginCli = pluginPick
    ? cliRecord.choices.find((choice) => appCli(choice.value) === pluginPick.agent.cli)
    : undefined;
  const usingPluginsAgent = Boolean(matchedPluginCli && pluginPick);

  const wfCliVal = usingPluginsAgent ? matchedPluginCli!.value : baseWfCli;
  const wfModelSource = wfModel ?? modelRecord;
  const rawWfModelVal = usingPluginsAgent
    ? (pluginPick!.agent.model || modelsOf(cliRecord, wfCliVal)[0]?.value || "")
    : String(wfModelSource.value ?? "");
  const effectiveWfModelVal = usingPluginsAgent
    ? rawWfModelVal
    : String(wfModelSource.instead || wfModelSource.value || "");
  const wfEffortVal = usingPluginsAgent
    ? pluginPick!.agent.effort
    : String((wfEffort ?? effortRecord).value ?? "");

  const cliShown = pendingAgent.cli ?? (lane ? laneCli : wfCliVal);
  const effectiveCli = cliShown || wfCliVal;
  const laneModel = ownModel ? String(modelRecord.value ?? "") : "";
  const modelShown = pendingAgent.model ?? (lane ? laneModel : rawWfModelVal);
  const rawEffectiveModel = modelShown || rawWfModelVal;
  const serviceInstead = pendingAgent.cli === undefined && pendingAgent.model === undefined ? modelRecord.instead : null;
  // Prefer the service's effective model when presenting read-only state or choosing efforts, while keeping raw saved value.
  let effectiveModel = rawEffectiveModel;
  if (!usingPluginsAgent) {
    if (serviceInstead) effectiveModel = serviceInstead;
    else if (pendingAgent.model !== undefined) effectiveModel = pendingAgent.model || effectiveWfModelVal;
  }
  const laneEffort = ownEffort ? String(effortRecord.value ?? "") : "";
  const effortShown = pendingAgent.effort ?? (lane ? laneEffort : wfEffortVal);
  const effectiveEffort = effortShown || wfEffortVal;

  // Correct a model listed under another CLI in `choices` (owner only); never write solely because `instead` exists.
  // Review (PR 4845, send lane repair to workflow): saves in the active scope (lane or workflow);
  // repairing to workflow from a lane with its own CLI would corrupt the workflow and sibling lanes.
  useEffect(() => {
    if (!serviceOn || !owned || !claimOpeningRepair() || allDefault || !rawEffectiveModel) return;
    if (pendingAgent.cli !== undefined || pendingAgent.model !== undefined || pendingAgent.effort !== undefined) return;
    const { hasPendingParent, suppressedRepair } = saver.agentState();
    if (hasPendingParent || suppressedRepair) return;
    const listed = modelsOf(cliRecord, effectiveCli);
    const inCurrent = listed.some((each) => each.value === rawEffectiveModel);
    const inOther = cliRecord.choices.some(
      (choice) => choice.value !== effectiveCli && (choice.models ?? []).some((each) => each.value === rawEffectiveModel),
    );
    if (inCurrent || !inOther || !modelRecord.instead) return;
    // An explicit cross-provider pick has no substitution. A replacement outside this list still needs the first model.
    const replacement =
      listed.some((each) => each.value === modelRecord.instead)
        ? modelRecord.instead
        : (listed[0]?.value ?? "");
    const takes = effortsOf(cliRecord, effectiveCli, replacement);
    const nextEffort = !effortShown || takes.includes(effectiveEffort) ? effortShown : "";
    const entries: (readonly [string, string])[] = nextEffort !== effortShown
      ? [["model", replacement], ["effort", nextEffort]]
      : [["model", replacement]];
    saver.saveAgent(entries, { cli: effectiveCli, model: replacement });
  }, [
    serviceOn,
    owned,
    allDefault,
    effectiveCli,
    rawEffectiveModel,
    effectiveEffort,
    effortShown,
    pendingAgent.cli,
    pendingAgent.model,
    pendingAgent.effort,
    cliRecord,
    modelRecord.instead,
    claimOpeningRepair,
    saver,
  ]);

  // Resolve role overrides before offering a model that would also change both credentials.
  if (asked && !credentials.isFetched) {
    return <p role="status" className="py-2.5 font-mono text-[11px] text-faint">Loading agent…</p>;
  }

  const cliModels = modelsOf(cliRecord, effectiveCli);
  const cliOptions: (readonly [string, string])[] = [
    ...(lane ? [["", `Same as ${workflowName}: ${choiceLabel(cliRecord, wfCliVal)}`] as const] : []),
    ...cliRecord.choices.map((choice) => [choice.value, choice.label] as const),
  ];
  const roles = refinementRoles(credentials.data, effectiveCli, lane);
  const [planner, builder] = roles;
  const split = (planner.saved || builder.saved) && planner.active !== builder.active;
  const inheritedModel = lane ? `Same as ${workflowName}: ${effectiveWfModelVal}` : undefined;
  const emptyEffortLabel = lane
    ? `Same as ${workflowName}: ${wfEffortVal || "the CLI's own default"}`
    : "The CLI's own default";
  /** Save CLI, then its first model (or empty on lane clear), then empty effort as one root agent change. */
  const onCliChange = (nextCli: string) => {
    if (!canEdit) return;
    const nextEffCli = nextCli || wfCliVal;
    const firstModel = lane && !nextCli ? "" : (modelsOf(cliRecord, nextEffCli)[0]?.value ?? "");
    saver.saveAgent(
      [["cli", nextCli], ["model", firstModel], ["effort", ""]],
      { cli: nextEffCli, model: firstModel || effectiveWfModelVal },
    );
  };

  /** Save model (materializing Plugins CLI/effort on first edit), clearing effort if incompatible. */
  const onModelChange = (nextModel: string, efforts: readonly string[], credentialId?: string) => {
    if (!canEdit) return;
    const nextEffModel = nextModel || effectiveWfModelVal;
    const takes = nextModel ? efforts : effortsOf(cliRecord, effectiveCli, nextEffModel);
    const { hasPendingParent } = saver.agentState();
    const materialize = usingPluginsAgent && !hasPendingParent;
    // Review (clear inherited workflow effort on a lane): saving "" deletes the lane's own effort key
    // so it inherits the workflow's, and the refinement service coerces incompatible inherited efforts to default.
    const currentEffort = materialize ? effectiveEffort : effortShown;
    const keepEffort = !currentEffort || takes.includes(currentEffort);
    const nextEffort = keepEffort ? currentEffort : "";
    let entries: (readonly [string, string | RoleWrite])[];
    if (materialize) {
      entries = [["cli", effectiveCli], ["model", nextModel], ["effort", nextEffort]];
    } else if (keepEffort) {
      entries = [["model", nextModel]];
    } else {
      entries = [["model", nextModel], ["effort", nextEffort]];
    }
    const cli = appCli(effectiveCli);
    // Save the model first so a refused model cannot move either role to a different account.
    // A later role refusal stops the batch. Reverting earlier saves could overwrite a concurrent edit.
    if (credentialId && cli && !split) {
      for (const { role } of roles) entries.push([role, { cli, lane: lane ?? "", credential_id: credentialId }]);
    }
    saver.saveAgent(entries, { cli: effectiveCli, model: nextEffModel });
  };

  /** Save effort (materializing Plugins CLI/model on first edit), dependent on pending CLI or model saves. */
  const onEffortChange = (nextEffort: string) => {
    if (!canEdit) return;
    const { hasPendingParent } = saver.agentState();
    const expected: AgentTarget = { cli: effectiveCli, model: effectiveModel };
    const entries: (readonly [string, string])[] = usingPluginsAgent && !hasPendingParent
      ? [["cli", effectiveCli], ["model", effectiveModel], ["effort", nextEffort]]
      : [["effort", nextEffort]];
    saver.saveAgent(entries, expected);
  };

  const effectiveCliLabel = choiceLabel(cliRecord, effectiveCli);

  const agyHelp = "With none picked, Antigravity runs at high, where the model has it.";
  const neutralHelp = effortRecord.help.replace(agyHelp, "").trim();
  const help = effectiveCli === "agy" ? [neutralHelp, agyHelp].filter(Boolean).join(" ") : neutralHelp;

  /** Render an inline staged-left notice for *field* when present. */
  const stagedNotice = (field: string): ReactNode => {
    const item = stagedLeftByField?.[field];
    if (!item || !onClearStaged) return null;
    const itemKey = `${item.lane}\0${item.name}`;
    return (
      <StagedLeftNotice
        item={item}
        clearing={clearingStagedKeys?.has(itemKey) ?? false}
        error={clearStagedErrors?.[itemKey]}
        onClear={() => onClearStaged(item)}
      />
    );
  };

  /** Keep the model and effort in separate settings rows. */
  const modelRows = (model: ReactNode, effort: ReactNode) => (
    <>
      <div role="group" aria-label={modelRecord.label} className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
        <span className="self-start text-[12px] text-muted">{modelRecord.label}</span>
        <div className="min-w-0 space-y-1">
          {model}
          {stagedNotice("model")}
          {modelRecord.help ? <p className="text-[11px] text-muted">{modelRecord.help}</p> : null}
        </div>
      </div>
      <div role="group" aria-label={effortRecord.label} className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
        <span className="self-start text-[12px] text-muted">{effortRecord.label}</span>
        <div className="min-w-0 space-y-1">
          {effort}
          {stagedNotice("effort")}
          {help ? <p className="text-[11px] text-muted">{help}</p> : null}
        </div>
      </div>
    </>
  );

  /** Open the workflow's Custom models disclosure and focus its input when refinement is on. */
  const onAddCustom = serviceOn && !lane
    ? () => {
      if (custom.current) {
        custom.current.open = true;
        custom.current.querySelector("input")?.focus();
      }
    }
    : undefined;

  return (
    <>
      <div role="group" aria-label={cliRecord.label} className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
        <span className="self-start text-[12px] text-muted">{cliRecord.label}</span>
        <div className="min-w-0 space-y-1">
          {owned ? (
            <select
              className="input max-w-full text-[12px]"
              aria-label={cliRecord.label}
              title={canEdit ? undefined : OFF_TITLE}
              value={cliShown}
              onChange={(event) => onCliChange(event.target.value)}
            >
              <SelectOptions options={cliOptions} value={cliShown} lockOthers={!canEdit} />
            </select>
          ) : (
            <p className="break-words text-[12px]">{effectiveCliLabel}</p>
          )}
          {stagedNotice("cli")}
          {cliRecord.help ? <p className="text-[11px] text-muted">{cliRecord.help}</p> : null}
        </div>
      </div>

      {canEdit ? (
        <LoopModelCombobox
          userId={userId} cli={effectiveCli} models={cliModels} credentials={builder.offered?.credentials}
          active={builder.active} disabled={changingRole > 0} model={modelShown} effectiveModel={effectiveModel} label={modelRecord.label}
          inherit={inheritedModel} effort={effortShown} effortLabel={effortRecord.label} defaultEffort={emptyEffortLabel}
          onModel={onModelChange} onEffort={onEffortChange}
          split={split} rolesToCheck={split ? roles : undefined}
          settingsLink={<Link className="text-accent underline" href={workflowSettingsHref(workflowId, lane)}>Edit credentials</Link>}
          onAdd={onAddCustom}
        >
          {modelRows}
        </LoopModelCombobox>
      ) : modelRows(
        <p className="break-words text-[12px]">{effectiveModel}</p>,
        <p className="break-words text-[12px]">{effectiveEffort || "The CLI's own default"}</p>,
      )}

      {owned && !lane ? (
        <YourModelsRow
          workflowId={workflowId}
          userId={userId}
          disclosure={custom}
          cli={effectiveCli}
          cliLabel={effectiveCliLabel}
          models={cliModels}
          efforts={effortChoicesOf(cliRecord, serviceEfforts)}
          serviceOn={serviceOn}
          onAccessLost={onAccessLost}
          canKeepWriting={canKeepWriting}
          scopeManaged={scopeManaged}
        />
      ) : null}

      {asked ? (
        place.credentialMode === "summary" ? (
          <WorkflowCredentialSummary
            serviceCli={effectiveCli}
            cliName={effectiveCliLabel}
            credentials={credentials}
            place={place}
          />
        ) : (
          <WorkflowCredentialField
            serviceCli={effectiveCli}
            cliName={effectiveCliLabel}
            credentials={credentials}
            place={place}
            saveRole={saver.saveRole}
            usingPluginsAgent={usingPluginsAgent}
          />
        )
      ) : null}
    </>
  );
}
