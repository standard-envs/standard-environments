"use client";

import { useCallback, useRef } from "react";
import type { SettingsSave } from "@/components/model-sampling-form";

/** Await the selected model forms before a launcher creates any runs. */
export function useModelSettings() {
  const forms = useRef(new Map<string, SettingsSave>());
  const register = useCallback((id: string, save: SettingsSave | null) => {
    if (save) forms.current.set(id, save);
    else forms.current.delete(id);
  }, []);
  const save = async () => {
    for (const apply of [...forms.current.values()]) {
      if (!await apply()) throw new Error("Model settings were not applied. Check the settings form and try again.");
    }
  };
  return { register, save };
}
