"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { SettingFailure } from "@/components/loop-settings-alert";
import { refusalOf } from "@/components/workflow-refinement";
import { accessErrorStatus } from "@/components/workflow-setting-field";
import {
  refinementKeys,
  saveRefinementModel,
  type RefinementModelChange,
  type RefinementSetting,
  type SettingModel,
} from "@/data/refinement-client";
import { isViewerClientRetired } from "@/lib/viewer-cache";

const OFF_TITLE = "Refinement is not switched on yet";
const EMPTY_EFFORTS: ReadonlySet<string> = new Set();

/** Engine-ordered efforts when supplied; otherwise built-ins first, then added-only efforts. */
// Older services omit setting_efforts, so shadowing the sole built-in for an effort moves it last.
export function effortChoicesOf(
  cliRecord: RefinementSetting,
  serviceEfforts?: readonly string[] | null,
): readonly string[] {
  if (serviceEfforts !== undefined && serviceEfforts !== null) return serviceEfforts;
  const seen = new Set<string>();
  for (const addedOnly of [false, true]) {
    for (const choice of cliRecord.choices) {
      for (const model of choice.models ?? []) {
        if (Boolean(model.added) !== addedOnly) continue;
        for (const effort of model.efforts) seen.add(effort);
      }
    }
  }
  return [...seen];
}

/** Workflow-only owner control for adding or removing custom models on the chosen CLI. */
export function YourModelsRow({
  workflowId,
  userId,
  cli,
  cliLabel,
  models,
  efforts,
  serviceOn,
  onAccessLost,
  canKeepWriting,
}: {
  workflowId: string;
  userId: string;
  cli: string;
  cliLabel: string;
  models: readonly SettingModel[];
  efforts: readonly string[];
  serviceOn: boolean;
  onAccessLost?: (status: 401 | 403 | 404) => void;
  canKeepWriting?: () => boolean;
}) {
  const client = useQueryClient();
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const [draft, setDraft] = useState<{ cli: string; name: string; checked: ReadonlySet<string> }>({
    cli,
    name: "",
    checked: EMPTY_EFFORTS,
  });
  const name = draft.cli === cli ? draft.name : "";
  const checked = draft.cli === cli ? draft.checked : EMPTY_EFFORTS;

  /** Return whether this scope may still mutate or refresh settings queries. */
  const isActive = () => !isViewerClientRetired(client) && (!canKeepWriting || canKeepWriting());

  const change = useMutation({
    mutationFn: (body: RefinementModelChange) => saveRefinementModel(workflowId, body),
    onSuccess: (_data, variables) => {
      if (!isActive()) return;
      if (!variables.remove && mountedRef.current) {
        const sentEfforts = variables.efforts ?? [];
        setDraft((now) => {
          const sameEfforts =
            now.checked.size === sentEfforts.length && sentEfforts.every((effort) => now.checked.has(effort));
          if (now.cli !== variables.cli || now.name !== variables.model || !sameEfforts) return now;
          return { cli: variables.cli, name: "", checked: EMPTY_EFFORTS };
        });
      }
      // POST returns workflow settings only; refetch scoped queries rather than replacing lane caches.
      return client.invalidateQueries({ queryKey: refinementKeys.settings(userId, workflowId) });
    },
    onError: (error) => {
      const lost = accessErrorStatus(error);
      if (lost !== null && isActive()) onAccessLost?.(lost);
    },
  });

  // Match dev drawYours(): changing Agent CLI drops the prior draft and refusal even if switched back.
  const prevCliRef = useRef(cli);
  const resetChange = change.reset;
  useEffect(() => {
    if (prevCliRef.current === cli) return;
    prevCliRef.current = cli;
    setDraft({ cli, name: "", checked: EMPTY_EFFORTS });
    resetChange();
  }, [cli, resetChange]);

  /** Toggle one effort checkbox in the draft for the current CLI. */
  const toggleEffort = (effort: string) => {
    if (!serviceOn) return;
    setDraft((was) => {
      const base = was.cli === cli ? was.checked : EMPTY_EFFORTS;
      const baseName = was.cli === cli ? was.name : "";
      const next = new Set(base);
      if (next.has(effort)) next.delete(effort);
      else next.add(effort);
      return { cli, name: baseName, checked: next };
    });
    if (change.isError) change.reset();
  };

  const added = models.filter((model) => model.added);
  const showError = change.isError && accessErrorStatus(change.error) === null && change.variables?.cli === cli;

  return (
    <div role="group" aria-label="Your models" className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
      <span className="self-start text-[12px] text-muted">Your models</span>
      <div className="min-w-0 space-y-2">
        {added.length > 0 ? (
          <div className="flex flex-wrap gap-1.5">
            {added.map((model) => {
              const removeLabel = `Take ${model.value} off ${cliLabel}'s list`;
              return (
                <span
                  key={model.value}
                  className="inline-flex items-center gap-1 rounded border border-border bg-elev px-2 py-0.5 font-mono text-[11px]"
                >
                  <span>{model.efforts.length ? `${model.value} (${model.efforts.join(", ")})` : model.value}</span>
                  <button
                    type="button"
                    className="text-muted hover:text-ink"
                    aria-label={removeLabel}
                    title={serviceOn ? removeLabel : OFF_TITLE}
                    disabled={!serviceOn || change.isPending}
                    onClick={() => {
                      if (!serviceOn || !isActive()) return;
                      change.mutate({ cli, model: model.value, remove: true });
                    }}
                  >
                    ×
                  </button>
                </span>
              );
            })}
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
              const nextName = event.target.value;
              setDraft((was) => ({ cli, name: nextName, checked: was.cli === cli ? was.checked : EMPTY_EFFORTS }));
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
            onClick={() => {
              if (!serviceOn || !isActive()) return;
              change.mutate({ cli, model: name, efforts: efforts.filter((effort) => checked.has(effort)) });
            }}
          >
            Add to {cliLabel}
          </button>
        </div>
        {showError ? (
          <SettingFailure field="Your models" text={`Could not change the model list: ${refusalOf(change.error)}`} />
        ) : null}
        <p className="text-[11px] text-muted">
          Adds or removes models for this CLI across your workflows. Leave efforts unchecked if the model name includes its effort.
        </p>
      </div>
    </div>
  );
}
