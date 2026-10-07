"use client";

import { useCallback, useRef } from "react";
import type { SettingsSave } from "@/components/model-sampling-form";

export interface StudioSettingsModel {
  endpointId: string;
  gatewayAlias: string;
}

/** Await the selected model forms before a launcher creates any runs. */
export function useModelSettings() {
  const forms = useRef(new Map<string, { model: StudioSettingsModel; apply: SettingsSave }>());
  const register = useCallback((model: StudioSettingsModel, save: SettingsSave | null) => {
    const id = JSON.stringify([model.endpointId, model.gatewayAlias]);
    if (save) forms.current.set(id, {model, apply: save});
    else forms.current.delete(id);
  }, []);
  const save = async () => {
    const selected = [...forms.current.values()];
    const endpoints = new Set<string>();
    for (const {model} of selected) {
      if (endpoints.has(model.endpointId)) {
        throw new Error("A Studio server can serve one model at a time. Choose the same model for its targets and judge, or use separate servers.");
      }
      endpoints.add(model.endpointId);
    }
    for (const {apply} of selected) {
      if (!await apply()) throw new Error("Model settings were not applied. Check the settings form and try again.");
    }
  };
  return { register, save };
}
