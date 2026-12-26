"use client";

import { useRef, useState } from "react";
import { ModelSamplingForm, type ModelSamplingFormProps } from "./model-sampling-form";
import { StudioLoadForm, type StudioLoadFormProps, type StudioSettingsController } from "./studio-load-form";

export type ModelSettingsFormProps = StudioLoadFormProps & Pick<ModelSamplingFormProps, "onSave" | "onSaveReady" | "onPendingChange">;

/** One save action for sampling and the verified Studio configuration. */
export function ModelSettingsForm({ onSave, onSaveReady, onPendingChange, ...loadProps }: ModelSettingsFormProps) {
  const controller = useRef<StudioSettingsController | null>(null);
  const loadedDuringSave = useRef(false);
  const [loadState, setLoadState] = useState({ dirty: true, valid: false, automatic: false });
  /** Mark this save attempt as refreshed before reconciling endpoint metadata. */
  const onLoaded = () => {
    loadedDuringSave.current = true;
    return loadProps.onLoaded();
  };
  return <ModelSamplingForm
    endpointId={loadProps.endpointId} model={loadProps.model} onSave={onSave}
    onSaveReady={onSaveReady} onPendingChange={onPendingChange}
    allowAutomaticLoad={loadState.automatic}
    loadDirty={loadState.dirty} loadInvalid={!loadState.valid}
    onSaveStart={() => { loadedDuringSave.current = false; }}
    onSaveFailed={async () => {
      if (loadedDuringSave.current) return;
      loadedDuringSave.current = true;
      await loadProps.onLoaded();
    }}
    applyLoad={async (automatic) => {
      if (!controller.current) throw new Error("Model settings are not ready.");
      if (!(automatic && controller.current.automatic)) await controller.current.apply();
    }}
  >
    <StudioLoadForm {...loadProps} onLoaded={onLoaded} embedded onController={(next) => {
      controller.current = next;
      setLoadState((previous) => previous.dirty === next.dirty && previous.valid === next.valid && previous.automatic === next.automatic
        ? previous : { dirty: next.dirty, valid: next.valid, automatic: next.automatic });
    }} />
  </ModelSamplingForm>;
}
