"use client";

import { useRef, useState } from "react";
import { ModelSamplingForm, type ModelSamplingFormProps } from "./model-sampling-form";
import { StudioLoadForm, type StudioLoadFormProps, type StudioSettingsController } from "./studio-load-form";

export type ModelSettingsFormProps = StudioLoadFormProps & Pick<ModelSamplingFormProps, "onSave" | "onSaveReady" | "onPendingChange">;

/** One save action for sampling and the verified Studio configuration. */
export function ModelSettingsForm({ onSave, onSaveReady, onPendingChange, ...loadProps }: ModelSettingsFormProps) {
  const controller = useRef<StudioSettingsController | null>(null);
  const [loadState, setLoadState] = useState({ dirty: true, valid: false, automatic: false });
  return <ModelSamplingForm
    endpointId={loadProps.endpointId} model={loadProps.model} onSave={onSave}
    onSaveReady={onSaveReady} onPendingChange={onPendingChange}
    allowAutomaticLoad={loadState.automatic}
    loadDirty={loadState.dirty} loadInvalid={!loadState.valid}
    applyLoad={async (automatic) => {
      if (!controller.current) throw new Error("Model settings are not ready.");
      if (!(automatic && controller.current.automatic)) await controller.current.apply();
    }}
  >
    <StudioLoadForm {...loadProps} embedded onController={(next) => {
      controller.current = next;
      setLoadState((previous) => previous.dirty === next.dirty && previous.valid === next.valid && previous.automatic === next.automatic
        ? previous : { dirty: next.dirty, valid: next.valid, automatic: next.automatic });
    }} />
  </ModelSamplingForm>;
}
