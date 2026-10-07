import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { EndpointModel, StudioLoadStatus } from "@/contracts";
import { ModelSettingsForm } from "./model-settings-form";
import type { SettingsSave } from "./model-sampling-form";

const ENDPOINT_ID = "1a2b3c4d-0000-4000-8000-000000000001";

/** A model with the metadata supplied to the settings editor. */
function model(overrides: Partial<EndpointModel> = {}): EndpointModel {
  return {
    modelId: "qwen/qwen3.8-27b",
    displayName: "Qwen 3.8 27B",
    gatewayAlias: "sh-1a2b3c4d-qwen-qwen3.8-27b",
    harborModelName: "openai/sh-1a2b3c4d-qwen-qwen3.8-27b",
    supportsTools: true,
    supportsVision: false,
    supportsReasoning: null,
    contextLength: 40553,
    loaded: false,
    modelFormat: "gguf",
    quantization: "UD-IQ1_M",
    declaredQuantization: null,
    quantizationSource: "probed",
    trainingContextLength: 262144,
    parameterCount: null,
    sizeBytes: null,
    parallelSlots: null,
    speculativeDecoding: null,
    serverBuild: null,
    judgeCertified: false,
    seenAt: "2026-09-02T10:00:00Z",
    loadOptions: {
      nativeContextLength: 262144,
      contextLength: 40553,
      parallelSlots: 4,
      ggufVariant: "UD-IQ1_M",
      speculativeDecoding: true,
      serverBuild: "b10840-58670d128",
    },
    ...overrides,
  };
}

/** A terminal response from the Studio control API. */
function idleStatus(state: StudioLoadStatus["state"]): StudioLoadStatus {
  return {
    state,
    phase: null,
    fraction: null,
    bytesLoaded: null,
    bytesTotal: null,
    error: null,
    startedAt: null,
  };
}


describe("Save settings", () => {
  it("saves entered context and sampling together from initially blank load fields", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loaded"));
    render(<ModelSettingsForm endpointId={ENDPOINT_ID}
      model={model({loadOptions: {nativeContextLength: null, contextLength: null,
        parallelSlots: null, ggufVariant: "Q4_K_M", speculativeDecoding: null, serverBuild: null}})}
      onSave={onSave} onLoad={onLoad} onUnload={vi.fn()} onLoadProgress={vi.fn()} onLoaded={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("Context length"), {target: {value: "128000"}});
    fireEvent.change(screen.getByLabelText("Lanes"), {target: {value: "1"}});
    fireEvent.click(screen.getByRole("button", {name: "Save settings"}));
    await waitFor(() => expect(onLoad).toHaveBeenCalledWith(ENDPOINT_ID, expect.any(String),
      expect.objectContaining({contextLength: 128000, lanes: 1, ggufVariant: "Q4_K_M"})));
    expect(onSave).toHaveBeenCalledOnce();
    expect(screen.queryByRole("button", {name: "Save sampling"})).toBeNull();
    expect(screen.queryByRole("button", {name: "Load"})).toBeNull();
  });

  it("keeps edits and refuses launch when the server reports a context mismatch", async () => {
    let save: SettingsSave | null = null;
    render(<ModelSettingsForm endpointId={ENDPOINT_ID} model={model()}
      onSave={vi.fn().mockResolvedValue(undefined)}
      onSaveReady={(next) => {save = next;}}
      onLoad={vi.fn().mockResolvedValue({...idleStatus("failed"), error: "requested 128000, actual 4096"})}
      onUnload={vi.fn()} onLoadProgress={vi.fn()} onLoaded={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("Context length"), {target: {value: "128000"}});
    expect(await save!()).toBe(false);
    await waitFor(() => expect(screen.getByLabelText("Context length")).toHaveValue(128000));
    expect(screen.getAllByText(/requested 128000, actual 4096/).length).toBeGreaterThan(0);
  });

  it("prefills saved preferences and avoids a reload for sampling-only saves", async () => {
    const onLoad = vi.fn();
    render(<ModelSettingsForm endpointId={ENDPOINT_ID} model={model({loaded: true})}
      onSave={vi.fn().mockResolvedValue(undefined)} onLoad={onLoad}
      onUnload={vi.fn()} onLoadProgress={vi.fn()} onLoaded={vi.fn()} />);
    expect(screen.getByLabelText("Context length")).toHaveValue(40553);
    expect(screen.getByRole("button", {name: "Save settings"})).toBeDisabled();
    expect(onLoad).not.toHaveBeenCalled();
  });
});
