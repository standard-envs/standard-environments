import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { EndpointModel, StudioLoadStatus } from "@/contracts";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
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

  it("live-verifies unchanged settings before launch without reloading", async () => {
    let save: SettingsSave | null = null;
    const onLoad = vi.fn();
    const onProgress = vi.fn().mockResolvedValue({...idleStatus("failed"), error: "requested 40553, actual 4096"});
    render(<ModelSettingsForm endpointId={ENDPOINT_ID} model={model({loaded: true})}
      onSaveReady={(next) => {save = next;}} onSave={vi.fn().mockResolvedValue(undefined)}
      onLoad={onLoad} onUnload={vi.fn()} onLoadProgress={onProgress} onLoaded={vi.fn()} />);
    await act(async () => { expect(await save!()).toBe(false); });
    expect(onProgress).toHaveBeenCalledOnce();
    expect(onLoad).not.toHaveBeenCalled();
    expect(screen.getAllByText(/actual 4096/).length).toBeGreaterThan(0);
  });

  it("keeps edits and refuses launch when the server reports a context mismatch", async () => {
    let save: SettingsSave | null = null;
    render(<ModelSettingsForm endpointId={ENDPOINT_ID} model={model()}
      onSave={vi.fn().mockResolvedValue(undefined)}
      onSaveReady={(next) => {save = next;}}
      onLoad={vi.fn().mockResolvedValue({...idleStatus("failed"), error: "requested 128000, actual 4096"})}
      onUnload={vi.fn()} onLoadProgress={vi.fn()} onLoaded={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("Context length"), {target: {value: "128000"}});
    await act(async () => { expect(await save!()).toBe(false); });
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
  it("preserves a saved automatic variant without reloading the observed quantization", () => {
    const current = model({loaded: true});
    render(<ModelSettingsForm endpointId={ENDPOINT_ID}
      model={{...current, loadOptions: {...current.loadOptions!, requested: {
        contextLength: 40553, lanes: 4, ggufVariant: null, cacheTypeKv: null,
        speculativeType: null, gpuMemoryMode: null, llamaExtraArgs: [],
      }}}}
      onSave={vi.fn()} onLoad={vi.fn()} onUnload={vi.fn()}
      onLoadProgress={vi.fn()} onLoaded={vi.fn()} />);
    expect(screen.getByLabelText("GGUF variant")).toHaveValue("");
    expect(screen.getByRole("button", {name: "Save settings"})).toBeDisabled();
  });

  it("saves a sampling edit without reloading a matching model", async () => {
    const onLoad = vi.fn();
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(<ModelSettingsForm endpointId={ENDPOINT_ID} model={model({loaded: true,
      sampling: {temperature: 1}, samplingFields: [{name: "temperature", label: "Temperature",
        description: "Temperature", kind: "float", minimum: 0, maximum: 2,
        exclusiveMinimum: false, protocols: ["openai_compatible"]}]})}
      onSave={onSave} onLoad={onLoad} onUnload={vi.fn()} onLoadProgress={vi.fn()} onLoaded={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("Temperature"), {target: {value: "0.7"}});
    fireEvent.click(screen.getByRole("button", {name: "Save settings"}));
    await waitFor(() => expect(onSave).toHaveBeenCalledWith(ENDPOINT_ID, expect.any(String), {temperature: 0.7}));
    expect(onLoad).not.toHaveBeenCalled();
  });

  it("prefills the saved request ahead of observed values", () => {
    const current = model();
    render(<ModelSettingsForm endpointId={ENDPOINT_ID} model={{...current, loadOptions: {
      ...current.loadOptions!, requested: {contextLength: 128000, lanes: 2, ggufVariant: "Q4_K_M",
        cacheTypeKv: "q8_0", speculativeType: null, gpuMemoryMode: null, llamaExtraArgs: []}}}}
      onSave={vi.fn()} onLoad={vi.fn()} onUnload={vi.fn()} onLoadProgress={vi.fn()} onLoaded={vi.fn()} />);
    expect(screen.getByLabelText("Context length")).toHaveValue(128000);
    expect(screen.getByLabelText("Lanes")).toHaveValue(2);
    expect(screen.getByLabelText("KV cache type")).toHaveValue("q8_0");
  });

  it("leaves an untouched unloaded model with unknown lanes for worker auto-load", async () => {
    let save: SettingsSave | null = null;
    const onLoad = vi.fn();
    const current = model();
    render(<ModelSettingsForm endpointId={ENDPOINT_ID} model={{...current,
      loadOptions: {...current.loadOptions!, parallelSlots: null}}}
      onSaveReady={(next) => {save = next;}} onSave={vi.fn().mockResolvedValue(undefined)}
      onLoad={onLoad} onUnload={vi.fn()} onLoadProgress={vi.fn()} onLoaded={vi.fn()} />);
    await act(async () => { expect(await save!()).toBe(true); });
    expect(onLoad).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("Context length"), {target: {value: "128000"}});
    await act(async () => { expect(await save!()).toBe(false); });
  });

  it("keeps awaiting a server load after the wait budget and joins concurrent saves", async () => {
    vi.useFakeTimers();
    try {
      let save: SettingsSave | null = null;
      const onSave = vi.fn().mockResolvedValue(undefined);
      const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
      const onProgress = vi.fn().mockResolvedValue(idleStatus("loading"));
      installFakeEventSource();
      const { Wrapper } = liveWrapper();
      render(<ModelSettingsForm endpointId={ENDPOINT_ID} model={model()}
        onSaveReady={(next) => {save = next;}} onSave={onSave} onLoad={onLoad}
        onUnload={vi.fn()} onLoadProgress={onProgress} onLoaded={vi.fn()} />, { wrapper: Wrapper });
      let completed = false;
      let pending: Promise<boolean>;
      await act(async () => {pending = save!().then((value) => {completed = true; return value;});});
      const joined = save!();
      // Past the server's wait budget, the save still waits, sampling the load while the tab is visible.
      await act(async () => {await vi.advanceTimersByTimeAsync(902_000);});
      expect(completed).toBe(false);
      expect(onProgress).toHaveBeenCalled();
      onProgress.mockResolvedValue(idleStatus("loaded"));
      const [subject] = streamSubjects();
      expect(subject).toMatch(/^endpoints:/);
      await act(async () => {emitChange([subject!]); await vi.advanceTimersByTimeAsync(1);});
      expect(await pending!).toBe(true);
      expect(await joined).toBe(true);
      expect(onSave).toHaveBeenCalledOnce();
      expect(onLoad).toHaveBeenCalledOnce();
    } finally {vi.useRealTimers(); vi.unstubAllGlobals();}
  });

});
