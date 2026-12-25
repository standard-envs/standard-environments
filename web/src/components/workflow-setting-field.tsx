"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { agentText, AgentSettingField, type AgentDraft } from "@/components/workflow-agent-field";
import { refusalOf } from "@/components/workflow-refinement";
import { Chip } from "@/components/ui/chip";
import { FieldHelp } from "@/components/ui/field-help";
import {
  refinementKeys,
  saveRefinementSetting,
  type AgentPick,
  type RefinementSetting,
} from "@/data/refinement-client";

/** The types whose value is what a person typed. */
const TYPED: ReadonlySet<string> = new Set(["long_text", "text", "folders"]);

/** Where a value comes from that the level shown did not save. */
const ORIGINS: Readonly<Record<string, string>> = { default: "Default", plugins: "Settings, Plugins" };

/** Where one setting is shown: the workflow's own, or a lane's. */
export interface SettingPlace {
  readonly workflowId: string;
  readonly userId: string;
  readonly workflowName: string;
  /** Undefined on the workflow's own settings. */
  readonly lane?: string;
  readonly owned: boolean;
}

/** The label of a choice's value, or the value itself for one with no choice. */
function choiceLabel(setting: RefinementSetting, value: unknown): string {
  return setting.choices.find((choice) => choice.value === value)?.label ?? String(value ?? "");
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

/** One setting: its label and help, a control for the owner by its type, and where its value comes from. */
export function SettingRow({ setting, inherited, place }: {
  setting: RefinementSetting;
  /** The workflow's record of the same setting, on a lane. */
  inherited?: RefinementSetting;
  place: SettingPlace;
}) {
  const { workflowId, userId, lane, owned } = place;
  const client = useQueryClient();
  const [draft, setDraft] = useState<string | AgentDraft | null>(null);
  const save = useMutation({
    // One field's changes go one after another, so an older value never lands last.
    scope: { id: `refinement-setting ${workflowId} ${lane ?? ""} ${setting.name}` },
    mutationFn: (value: string | AgentPick) => saveRefinementSetting(workflowId, setting.name, value, lane),
    /** Stays "Saving…" until the settings are read again. */
    onSuccess: () => client.invalidateQueries({ queryKey: refinementKeys.settings(userId, workflowId) }),
  });
  /** Save *value*; what was typed stays on screen until this very value is saved. */
  const send = (value: string | AgentPick) => {
    setDraft(value);
    save.mutate(value, { onSuccess: () => setDraft((now) => (now === value ? null : now)) });
  };
  /** Keep what is being typed; what an earlier save said is about another value. */
  const change = (value: string | AgentDraft | null) => {
    setDraft(value);
    if (!save.isPending && !save.isIdle) save.reset();
  };
  const own = setting.inheritedFrom === (lane ? "lane" : "workflow");
  const controlled = owned && ["agent", "choice", "number", ...TYPED].includes(setting.type);
  // On a lane a choice's own list has the way back; on the workflow one is simply picked again.
  const clearable = own && setting.type !== "choice";
  const text = own ? setting.text : (inherited?.text ?? setting.text);

  let control;
  if (!controlled) {
    control = <p className="break-words whitespace-pre-wrap text-[12px]">{valueText(setting, text)}</p>;
  } else if (setting.type === "agent") {
    control = <AgentSettingField setting={setting} draft={draft as AgentDraft | null} onDraft={change} onPick={send} />;
  } else if (setting.type === "choice") {
    const saved = lane && !own ? "" : String(setting.value ?? "");
    // Review (PR 4559, keep a refused choice showing) does not hold: a choice saves as picked, and a select
    // reports only a change, so left showing it could not be picked again without picking another first.
    const shown = save.isPending ? String(save.variables) : saved;
    control = (
      <select className="input max-w-full text-[12px]" aria-label={setting.label} value={shown} onChange={(event) => send(event.target.value)}>
        {lane ? (
          <option value="">
            Same as {place.workflowName}: {choiceLabel(setting, (inherited ?? setting).value)}
          </option>
        ) : null}
        {setting.choices.map((choice) => (
          <option key={choice.value} value={choice.value}>{choice.label}</option>
        ))}
      </select>
    );
  } else {
    const number = setting.type === "number";
    const saved = own ? (number ? String(setting.value) : (setting.text ?? "")) : "";
    const typed = draft as string | null;
    let placeholder = "";
    if (!own) {
      if (number) placeholder = String(setting.value);
      else placeholder = text ?? (setting.set && setting.inheritedFrom === "default" ? "Default" : "");
    }
    if (setting.withheld !== null && typed === null) {
      control = (
        <div className="flex flex-wrap items-center gap-2 text-[12px]">
          <span>Set</span>
          <span className="text-muted">{setting.withheld}</span>
          <button type="button" className="button-secondary" onClick={() => change("")}>
            Replace
          </button>
        </div>
      );
    } else if (number || setting.type === "text") {
      /** Save a changed box; one left as it was drops back to the stored value. */
      const commit = () => {
        if (typed === null) return;
        if (typed === (save.isPending ? save.variables : saved)) {
          if (!save.isPending) setDraft(null);
          return;
        }
        // Review (PR 4559, send a number as one) does not hold: the refinement service takes digits as text and
        // has its own sentence for other text. Number("3x") would be sent as null, which clears the setting.
        send(typed);
      };
      control = (
        <input
          className="input w-full text-[12px]"
          aria-label={setting.label}
          // Text, not a number box, which empties itself on a slip and would clear the setting.
          inputMode={number ? "numeric" : undefined}
          value={typed ?? saved}
          placeholder={placeholder}
          onChange={(event) => change(event.target.value)}
          onBlur={commit}
          onKeyDown={(event) => {
            if (event.key === "Enter") commit();
          }}
        />
      );
    } else {
      // Saved only by the button, so a half-typed text never reaches a round.
      control = (
        <>
          <textarea
            className="input min-h-20 w-full text-[12px]"
            aria-label={setting.label}
            value={typed ?? saved}
            placeholder={placeholder}
            onChange={(event) => change(event.target.value)}
          />
          {typed !== null ? (
            <div className="flex gap-2">
              <button
                type="button"
                className="button-secondary"
                disabled={typed === saved || (save.isPending && typed === save.variables)}
                onClick={() => send(typed)}
              >
                Save
              </button>
              <button type="button" className="button-secondary" onClick={() => change(null)}>
                Cancel
              </button>
            </div>
          ) : null}
        </>
      );
    }
  }

  let origin = null;
  if (!own) {
    if (setting.set) origin = <Chip>{ORIGINS[setting.inheritedFrom] ?? "Workflow's"}</Chip>;
  } else if (controlled && clearable) {
    origin = (
      <button
        type="button"
        className="button-secondary"
        onClick={() => {
          setDraft(null);
          save.mutate("");
        }}
      >
        {lane ? "Use the workflow's" : "Use the default"}
      </button>
    );
  }

  return (
    <div role="group" aria-label={setting.label} className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
      <div className="flex items-center gap-1.5 self-start text-[12px] text-muted">
        <span>{setting.label}</span>
        <FieldHelp label={setting.label} what={setting.help} />
      </div>
      <div className="min-w-0 space-y-1">
        {control}
        {origin}
        {save.isPending ? <p role="status" className="text-[11px] text-muted">Saving…</p> : null}
        {/* "Saved." is about the value sent, so it never sits beside something newer that isn't saved. */}
        {save.isSuccess && draft === null ? <p role="status" className="text-[11px] text-ok">Saved.</p> : null}
        {save.isError ? <p role="alert" className="text-[11.5px] text-err">{refusalOf(save.error)}</p> : null}
      </div>
    </div>
  );
}
