import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { EndpointModel, StudioLoadStatus } from "@/contracts";

import { StudioLoadForm } from "./studio-load-form";

afterEach(() => {
  vi.useRealTimers();
});

const ENDPOINT_ID = "1a2b3c4d-0000-4000-8000-000000000001";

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

describe("StudioLoadForm prefill", () => {
  it("prefills context length from loadOptions.contextLength and lanes from parallelSlots", () => {
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={vi.fn()}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
      />,
    );
    expect(screen.getByLabelText(/context length/i)).toHaveValue(40553);
    expect(screen.getByLabelText(/lanes/i)).toHaveValue(4);
  });

  it("falls back to nativeContextLength when nothing is currently loaded", () => {
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({
          loadOptions: {
            nativeContextLength: 131072,
            contextLength: null,
            parallelSlots: null,
            ggufVariant: null,
            speculativeDecoding: null,
            serverBuild: null,
          },
        })}
        onLoad={vi.fn()}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
      />,
    );
    expect(screen.getByLabelText(/context length/i)).toHaveValue(131072);
  });

  it("never defaults lanes to a literal number when parallelSlots is null", () => {
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({
          loadOptions: {
            nativeContextLength: 131072,
            contextLength: null,
            parallelSlots: null,
            ggufVariant: null,
            speculativeDecoding: null,
            serverBuild: null,
          },
        })}
        onLoad={vi.fn()}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
      />,
    );
    expect(screen.getByLabelText(/lanes/i)).toHaveValue(null);
  });
});

describe("StudioLoadForm validation", () => {
  it("disables submit when lanes is blank", () => {
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({
          loadOptions: {
            nativeContextLength: 131072,
            contextLength: null,
            parallelSlots: null,
            ggufVariant: null,
            speculativeDecoding: null,
            serverBuild: null,
          },
        })}
        onLoad={vi.fn()}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
      />,
    );
    expect(screen.getByRole("button", { name: /load/i })).toBeDisabled();
  });

  it("disables submit when context length is below 1024", () => {
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={vi.fn()}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
      />,
    );
    fireEvent.change(screen.getByLabelText(/context length/i), {
      target: { value: "512" },
    });
    expect(screen.getByRole("button", { name: /load/i })).toBeDisabled();
  });
});

describe("StudioLoadForm submit", () => {
  it("sends the exact request, nulling blank optional fields and parsing extra args", async () => {
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loaded"));
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
      />,
    );
    fireEvent.change(screen.getByLabelText(/extra arguments/i), {
      target: { value: "--flash-attn\n\n--no-mmap" },
    });
    fireEvent.click(screen.getByRole("button", { name: /load/i }));
    await waitFor(() => expect(onLoad).toHaveBeenCalled());
    expect(onLoad).toHaveBeenCalledWith(
      ENDPOINT_ID,
      "sh-1a2b3c4d-qwen-qwen3.8-27b",
      {
        contextLength: 40553,
        lanes: 4,
        ggufVariant: "UD-IQ1_M",
        cacheTypeKv: null,
        speculativeType: null,
        gpuMemoryMode: null,
        llamaExtraArgs: ["--flash-attn", "--no-mmap"],
      },
    );
  });

  it("labels the button Reload when the model is already loaded", () => {
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loaded: true })}
        onLoad={vi.fn()}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
      />,
    );
    expect(screen.getByRole("button", { name: /reload/i })).toBeInTheDocument();
  });
});

describe("StudioLoadForm unload", () => {
  it("shows Unload only when the model is loaded, and calls onUnload", async () => {
    const onUnload = vi.fn().mockResolvedValue(undefined);
    const { rerender } = render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loaded: false })}
        onLoad={vi.fn()}
        onUnload={onUnload}
        onLoadProgress={vi.fn()}
      />,
    );
    expect(screen.queryByRole("button", { name: /^unload$/i })).toBeNull();

    rerender(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loaded: true })}
        onLoad={vi.fn()}
        onUnload={onUnload}
        onLoadProgress={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^unload$/i }));
    await waitFor(() =>
      expect(onUnload).toHaveBeenCalledWith(
        ENDPOINT_ID,
        "sh-1a2b3c4d-qwen-qwen3.8-27b",
      ),
    );
  });
});

describe("StudioLoadForm polling", () => {
  it("polls every 2s until loaded, then calls onLoaded and stops polling", async () => {
    vi.useFakeTimers();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    const onLoadProgress = vi
      .fn()
      .mockResolvedValueOnce({ ...idleStatus("loading"), phase: "downloading", fraction: 0.5 })
      .mockResolvedValueOnce(idleStatus("loaded"));
    const onLoaded = vi.fn();

    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
        onLoaded={onLoaded}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /load/i }));
    await vi.waitFor(() => expect(onLoad).toHaveBeenCalled());

    await vi.advanceTimersByTimeAsync(2000);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/downloading/i)).toBeInTheDocument();

    await vi.advanceTimersByTimeAsync(2000);
    expect(onLoadProgress).toHaveBeenCalledTimes(2);
    expect(onLoaded).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(4000);
    expect(onLoadProgress).toHaveBeenCalledTimes(2);
  });

  it("stops polling on failed and surfaces the error", async () => {
    vi.useFakeTimers();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    const onLoadProgress = vi
      .fn()
      .mockResolvedValue({ ...idleStatus("failed"), error: "server OOM" });

    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /load/i }));
    await vi.waitFor(() => expect(onLoad).toHaveBeenCalled());

    await vi.advanceTimersByTimeAsync(2000);
    expect(screen.getByText("server OOM")).toBeInTheDocument();

    await vi.advanceTimersByTimeAsync(4000);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
  });
});

describe("StudioLoadForm unload failure (PR 409 finding 4)", () => {
  it("surfaces an unload error and re-enables Unload", async () => {
    const onUnload = vi.fn().mockRejectedValue(new Error("server refused unload"));
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loaded: true })}
        onLoad={vi.fn()}
        onUnload={onUnload}
        onLoadProgress={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^unload$/i }));
    expect(await screen.findByText("server refused unload")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^unload$/i })).not.toBeDisabled();
  });
});

describe("StudioLoadForm remount on target change (PR 409 finding 1)", () => {
  it("resets prefill and stops polling the old alias when the key changes", async () => {
    vi.useFakeTimers();
    const modelA = model({ gatewayAlias: "sh-alias-a" });
    const modelB = model({
      gatewayAlias: "sh-alias-b",
      loadOptions: {
        nativeContextLength: 131072,
        contextLength: 8192,
        parallelSlots: 2,
        ggufVariant: "Q4_K_M",
        speculativeDecoding: false,
        serverBuild: null,
      },
    });
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    const onLoadProgress = vi.fn().mockResolvedValue(idleStatus("loading"));

    const { rerender } = render(
      <StudioLoadForm
        key="ep:sh-alias-a"
        endpointId={ENDPOINT_ID}
        model={modelA}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^load$/i }));
    await vi.waitFor(() =>
      expect(onLoad).toHaveBeenCalledWith(ENDPOINT_ID, "sh-alias-a", expect.anything()),
    );
    await vi.advanceTimersByTimeAsync(2000);
    expect(onLoadProgress).toHaveBeenCalledWith(ENDPOINT_ID, "sh-alias-a");
    const callsForAlias = (alias: string) =>
      onLoadProgress.mock.calls.filter((call) => call[1] === alias).length;
    const callsForAAfterFirstPoll = callsForAlias("sh-alias-a");

    rerender(
      <StudioLoadForm
        key="ep:sh-alias-b"
        endpointId={ENDPOINT_ID}
        model={modelB}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
      />,
    );

    expect(screen.getByLabelText(/context length/i)).toHaveValue(8192);
    expect(screen.getByLabelText(/lanes/i)).toHaveValue(2);

    await vi.advanceTimersByTimeAsync(6000);
    expect(callsForAlias("sh-alias-a")).toBe(callsForAAfterFirstPoll);
  });
});

describe("StudioLoadForm polling race safety (PR 409 finding 5)", () => {
  it("discards a poll response that resolves after the state moved on", async () => {
    vi.useFakeTimers();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    const onUnload = vi.fn().mockResolvedValue(undefined);
    let resolveStale: ((status: StudioLoadStatus) => void) | null = null;
    const stale = new Promise<StudioLoadStatus>((resolve) => {
      resolveStale = resolve;
    });
    const onLoadProgress = vi.fn().mockReturnValue(stale);

    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loaded: true })}
        onLoad={onLoad}
        onUnload={onUnload}
        onLoadProgress={onLoadProgress}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^reload$/i }));
    await vi.waitFor(() => expect(onLoad).toHaveBeenCalled());
    await vi.advanceTimersByTimeAsync(2000);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);

    // The state moves on (unload) while the poll response is still pending.
    fireEvent.click(screen.getByRole("button", { name: /^unload$/i }));
    await vi.advanceTimersByTimeAsync(0);
    expect(onUnload).toHaveBeenCalled();
    expect(screen.queryByRole("status")).toBeNull();

    resolveStale!({ ...idleStatus("loading"), phase: "downloading", fraction: 0.2 });
    await vi.advanceTimersByTimeAsync(0);

    expect(screen.queryByText(/downloading/i)).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
  });
});
