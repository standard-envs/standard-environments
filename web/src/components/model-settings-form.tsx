"use client";

import { useRef, useState } from "react";
import { ModelSamplingForm, type ModelSamplingFormProps } from "./model-sampling-form";
import { StudioLoadForm, type StudioLoadFormProps, type StudioSettingsController } from "./studio-load-form";

export type ModelSettingsFormProps = StudioLoadFormProps & Pick<ModelSamplingFormProps, "onSave" | "onSaveReady" | "onPendingChange">;

/** One save action for sampling and the verified Studio configuration. */
export function ModelSettingsForm({ onSave, onSaveReady, onPendingChange, ...loadProps }: ModelSettingsFormProps) {
  const controller = useRef<StudioSettingsController | null>(null);
  const [loadState, setLoadState] = useState({ dirty: true, valid: false });
  return <ModelSamplingForm
    endpointId={loadProps.endpointId} model={loadProps.model} onSave={onSave}
    onSaveReady={onSaveReady} onPendingChange={onPendingChange}
    loadDirty={loadState.dirty} loadInvalid={!loadState.valid}
    applyLoad={async () => {
      if (!controller.current) throw new Error("Model settings are not ready.");
      await controller.current.apply();
    }}
  >
    <StudioLoadForm {...loadProps} embedded onController={(next) => {
      controller.current = next;
      setLoadState((previous) => previous.dirty === next.dirty && previous.valid === next.valid
        ? previous : { dirty: next.dirty, valid: next.valid });
    }} />
  </ModelSamplingForm>;
}
