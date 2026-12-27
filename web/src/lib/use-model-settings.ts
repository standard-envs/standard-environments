"use client";

import { useCallback, useRef } from "react";
import type { SettingsSave } from "@/components/model-sampling-form";

export interface StudioSettingsModel {
  endpointId: string;
  gatewayAlias: string;
  aliases?: readonly string[];
}

/** Await the selected model forms before a launcher creates any runs. */
export function useModelSettings() {
  const forms = useRef(new Map<string, { model: StudioSettingsModel; apply: SettingsSave }>());
  /** Register one editor by endpoint and model, or remove an unmounted editor. */
  const register = useCallback((model: StudioSettingsModel, save: SettingsSave | null) => {
    const id = JSON.stringify([model.endpointId, model.gatewayAlias]);
    if (save) forms.current.set(id, {model, apply: save});
    else forms.current.delete(id);
  }, []);
  /** Check each submitted job's model composition before saving any editor. */
  const save = async (groups?: readonly (readonly string[])[]) => {
    const selected = [...forms.current.values()];
    const scopes = groups ?? [selected.map(({model}) => model.gatewayAlias)];
    for (const aliases of scopes) {
      const endpoints = new Set<string>();
      for (const {model} of selected) {
        const entryAliases = model.aliases ?? [model.gatewayAlias];
        if (!entryAliases.some((alias) => aliases.includes(alias))) continue;
        if (endpoints.has(model.endpointId)) {
          throw new Error("A Studio server can serve one model at a time within a run group. Choose the same model for its targets and judge, or use separate servers.");
        }
        endpoints.add(model.endpointId);
      }
    }
    for (const {apply} of selected) {
      if (!await apply()) throw new Error("Model settings were not applied. Check the settings form and try again.");
    }
  };
  return { register, save };
}
