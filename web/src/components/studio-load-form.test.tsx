import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { EndpointModel, StudioLoadStatus } from "@/contracts";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects, markReady } from "@/lib/live-events.test-support";
import { STUDIO_LOAD_HELP } from "@/lib/studio-load-help";

import { StudioLoadForm, type StudioLoadFormProps } from "./studio-load-form";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

/** Render the form inside a tab's live stream. */
function renderLive(ui: ReactElement) {
  installFakeEventSource();
  const { Wrapper } = liveWrapper();
  return render(ui, { wrapper: Wrapper });
}

/** Deliver the viewer's endpoints change a stored progress write sends. */
async function endpointsChanged() {
  // Let a resolved load reply subscribe and open the stream first.
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
  const [subject] = streamSubjects();
  expect(subject).toMatch(/^endpoints:/);
  await act(async () => {
    emitChange([subject!]);
    await vi.advanceTimersByTimeAsync(0);
  });
}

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
        onLoaded={vi.fn()}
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
        onLoaded={vi.fn()}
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
        onLoaded={vi.fn()}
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
        onLoaded={vi.fn()}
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
        onLoaded={vi.fn()}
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
        onLoaded={vi.fn()}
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

  it("locks every load field while its settings are being applied", async () => {
    // The request was captured at submit; an edit now would not be the one verified.
    const onLoad = vi.fn().mockReturnValue(new Promise(() => {}));
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
        onLoaded={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /load/i }));
    await waitFor(() => expect(onLoad).toHaveBeenCalled());
    expect(screen.getByLabelText(STUDIO_LOAD_HELP.contextLength.label)).toBeDisabled();
    expect(screen.getByLabelText(/extra arguments/i)).toBeDisabled();
  });

  it("mounts with the last load's settings and submits them unchanged", async () => {
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loaded"));
    const base = model();
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({
          loadOptions: {
            ...base.loadOptions!,
            settings: {
              cache_type_kv: "q8_0",
              speculative_type: "off",
              gpu_memory_mode: "manual",
              llama_extra_args: ["--top-k", "1"],
            },
          },
        })}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
        onLoaded={vi.fn()}
      />,
    );
    expect(screen.getByLabelText(/kv cache type/i)).toHaveValue("q8_0");
    expect(screen.getByLabelText(/speculative decoding/i)).toHaveValue("off");
    expect(screen.getByLabelText(/gpu memory mode/i)).toHaveValue("manual");
    expect(screen.getByLabelText(/extra arguments/i)).toHaveValue("--top-k\n1");
    fireEvent.click(screen.getByRole("button", { name: /load/i }));
    await waitFor(() => expect(onLoad).toHaveBeenCalled());
    expect(onLoad.mock.calls[0][2]).toMatchObject({
      cacheTypeKv: "q8_0",
      speculativeType: "off",
      gpuMemoryMode: "manual",
      llamaExtraArgs: ["--top-k", "1"],
    });
  });

  it("follows a refreshed report for the same model, but never over an unsent edit", async () => {
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loaded"));
    const base = model();
    const reporting = (kv: string, contextLength = 40553) =>
      model({
        loadOptions: {
          ...base.loadOptions!,
          contextLength,
          settings: { cache_type_kv: kv, speculative_type: "auto" },
        },
      });
    const form = (reported: EndpointModel) => (
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={reported}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
        onLoaded={vi.fn()}
      />
    );
    const { rerender } = render(form(reporting("q8_0")));
    expect(screen.getByLabelText(/kv cache type/i)).toHaveValue("q8_0");

    // The model was reloaded in Studio's own screen and the endpoint refreshed.
    rerender(form(reporting("q4_0", 32768)));
    expect(screen.getByLabelText(/kv cache type/i)).toHaveValue("q4_0");
    expect(screen.getByLabelText(/context length/i)).toHaveValue(32768);

    // What the owner is typing is theirs until they send it.
    fireEvent.change(screen.getByLabelText(/kv cache type/i), { target: { value: "f16" } });
    rerender(form(reporting("q5_1")));
    expect(screen.getByLabelText(/kv cache type/i)).toHaveValue("f16");

    // Once sent, the next report is the truth again, e.g. a value the server normalized.
    fireEvent.click(screen.getByRole("button", { name: /load/i }));
    await waitFor(() => expect(onLoad).toHaveBeenCalled());
    rerender(form(reporting("f16_normalized")));
    expect(screen.getByLabelText(/kv cache type/i)).toHaveValue("f16_normalized");
  });

  it("follows a new report again once an edit is put back as it was", () => {
    const base = model();
    const reporting = (kv: string) =>
      model({
        loadOptions: { ...base.loadOptions!, settings: { cache_type_kv: kv } },
      });
    const form = (reported: EndpointModel) => (
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={reported}
        onLoad={vi.fn()}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
        onLoaded={vi.fn()}
      />
    );
    const { rerender } = render(form(reporting("q8_0")));
    const field = () => screen.getByLabelText(/kv cache type/i);

    // Typed, then put back: nothing here is waiting to be sent.
    fireEvent.change(field(), { target: { value: "f16" } });
    fireEvent.change(field(), { target: { value: "q8_0" } });
    rerender(form(reporting("q4_0")));
    expect(field()).toHaveValue("q4_0");

    // The same when a report arrived while the edit was still there.
    fireEvent.change(field(), { target: { value: "f16" } });
    rerender(form(reporting("q5_1")));
    expect(field()).toHaveValue("f16");
    fireEvent.change(field(), { target: { value: "q4_0" } });
    rerender(form(reporting("q6_k")));
    expect(field()).toHaveValue("q6_k");

    // A report that says what the owner typed leaves nothing unsent either.
    fireEvent.change(field(), { target: { value: "f16" } });
    rerender(form(reporting("f16")));
    rerender(form(reporting("q8_0")));
    expect(field()).toHaveValue("q8_0");

    // Nor do fields typed to match a report that arrived during the edit.
    fireEvent.change(field(), { target: { value: "f16" } });
    rerender(form(reporting("q5_1")));
    fireEvent.change(field(), { target: { value: "q5_1" } });
    rerender(form(reporting("q4_k")));
    expect(field()).toHaveValue("q4_k");
  });

  it("labels the button Reload when the model is already loaded", () => {
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loaded: true })}
        onLoad={vi.fn()}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
        onLoaded={vi.fn()}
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
        onLoaded={vi.fn()}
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
        onLoaded={vi.fn()}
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

describe("StudioLoadForm live progress", () => {
  it("re-reads on each endpoints change until loaded, then calls onLoaded and stops listening", async () => {
    vi.useFakeTimers();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    const onLoadProgress = vi
      .fn()
      .mockResolvedValueOnce({ ...idleStatus("loading"), phase: "downloading", fraction: 0.5 })
      .mockResolvedValueOnce(idleStatus("loaded"));
    const onLoaded = vi.fn();

    renderLive(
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

    // The first sample is due 2 s after the load starts, not before.
    await vi.advanceTimersByTimeAsync(1_999);
    expect(onLoadProgress).not.toHaveBeenCalled();

    await endpointsChanged();
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/downloading/i)).toBeInTheDocument();

    await endpointsChanged();
    expect(onLoadProgress).toHaveBeenCalledTimes(2);
    expect(onLoaded).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(4000);
    expect(streamSubjects()).toEqual([]);
    expect(onLoadProgress).toHaveBeenCalledTimes(2);
  });

  it("stops listening on failed and surfaces the error", async () => {
    vi.useFakeTimers();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    const onLoadProgress = vi
      .fn()
      .mockResolvedValue({ ...idleStatus("failed"), error: "server OOM" });

    renderLive(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
        onLoaded={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /load/i }));
    await vi.waitFor(() => expect(onLoad).toHaveBeenCalled());

    await endpointsChanged();
    expect(screen.getByText("server OOM")).toBeInTheDocument();

    await vi.advanceTimersByTimeAsync(4000);
    expect(streamSubjects()).toEqual([]);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
  });
});

describe("StudioLoadForm progress sampling", () => {
  afterEach(() => vi.restoreAllMocks());

  /** Stub the document's visibility and tell its listeners. */
  function showTab(state: "hidden" | "visible") {
    vi.spyOn(document, "visibilityState", "get").mockReturnValue(state);
    document.dispatchEvent(new Event("visibilitychange"));
  }

  /** Let `ms` of fake time pass, flushing the reads and renders it causes. */
  async function pass(ms: number) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  }

  /** Start a load the API reports as running, and let the form subscribe. */
  async function loading(onLoadProgress: StudioLoadFormProps["onLoadProgress"], onLoaded = vi.fn()) {
    vi.useFakeTimers();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    const view = renderLive(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
        onLoaded={onLoaded}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^load$/i }));
    await vi.waitFor(() => expect(onLoad).toHaveBeenCalled());
    await pass(0);
    return { onLoaded, view };
  }

  it("reads a running load 2 s after each reply, and stops when a read finds it over", async () => {
    const onLoadProgress = vi
      .fn()
      .mockResolvedValueOnce({ ...idleStatus("loading"), phase: "mmap", fraction: 0.25 })
      .mockResolvedValueOnce({ ...idleStatus("loading"), phase: "mmap", fraction: 0.5 })
      .mockResolvedValueOnce(idleStatus("loaded"));
    const { onLoaded } = await loading(onLoadProgress);
    await pass(1_999);
    expect(onLoadProgress).not.toHaveBeenCalled();
    await pass(1);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("status")).toHaveTextContent("mmap · 25%");
    await pass(1_999);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
    await pass(1);
    expect(onLoadProgress).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("status")).toHaveTextContent("mmap · 50%");
    await pass(2_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(3);
    expect(onLoaded).toHaveBeenCalledTimes(1);
    await pass(60_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(3);
    expect(streamSubjects()).toEqual([]);
  });

  it("keeps its period when two replies are equal", async () => {
    const same = { ...idleStatus("loading"), phase: "mmap", fraction: 0.25 };
    const onLoadProgress = vi.fn().mockResolvedValue(same);
    await loading(onLoadProgress);
    for (const reads of [1, 2, 3]) {
      await pass(2_000);
      expect(onLoadProgress).toHaveBeenCalledTimes(reads);
    }
  });

  it("stops reading while the tab is hidden and resumes when it is shown", async () => {
    const onLoadProgress = vi.fn().mockResolvedValue({ ...idleStatus("loading"), phase: "mmap", fraction: 0.25 });
    await loading(onLoadProgress);
    await pass(2_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
    await act(async () => showTab("hidden"));
    await pass(60_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
    await act(async () => showTab("visible"));
    await pass(1_999);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
    await pass(1);
    expect(onLoadProgress).toHaveBeenCalledTimes(2);
  });

  it("stops reading when the form unmounts", async () => {
    const onLoadProgress = vi.fn().mockResolvedValue({ ...idleStatus("loading"), phase: "mmap", fraction: 0.25 });
    const { view } = await loading(onLoadProgress);
    await pass(2_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
    view.unmount();
    await pass(60_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
  });

  it("retries a failed read on the failure backoff, then keeps the period", async () => {
    const onLoadProgress = vi
      .fn()
      .mockRejectedValueOnce(new Error("network"))
      .mockResolvedValue({ ...idleStatus("loading"), phase: "mmap", fraction: 0.5 });
    await loading(onLoadProgress);
    await pass(2_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
    await pass(1_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("status")).toHaveTextContent("mmap · 50%");
    await pass(1_999);
    expect(onLoadProgress).toHaveBeenCalledTimes(2);
    await pass(1);
    expect(onLoadProgress).toHaveBeenCalledTimes(3);
  });

  it("reads a settings wait on the same period and settles it when a read finds the load over", async () => {
    vi.useFakeTimers();
    const base = model();
    const onController = vi.fn();
    const onLoaded = vi.fn();
    const onLoadProgress = vi
      .fn()
      .mockResolvedValueOnce(idleStatus("loading"))
      .mockResolvedValueOnce(idleStatus("loading"))
      .mockResolvedValueOnce(idleStatus("loaded"));
    renderLive(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loaded: true, loadOptions: { ...base.loadOptions!, settings: {
          cache_type_kv: "q8_0", speculative_type: "off", gpu_memory_mode: "auto",
          llama_extra_args: ["--flash-attn", "on"],
        } } })}
        onLoad={vi.fn()} onUnload={vi.fn()} onLoadProgress={onLoadProgress}
        onLoaded={onLoaded} onController={onController}
      />,
    );
    const applied = onController.mock.lastCall![0].apply() as Promise<void>;
    const outcome = applied.then(() => "resolved", (error: Error) => error.message);
    await pass(0);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
    await pass(2_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(2);
    await pass(2_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(3);
    expect(await outcome).toBe("resolved");
    expect(onLoaded).toHaveBeenCalled();
    expect(streamSubjects()).toEqual([]);
  });

  it("keeps a load running when a sampled read and its retries all fail, and samples again", async () => {
    const down = new Error("api restarting");
    const onLoadProgress = vi
      .fn()
      .mockRejectedValueOnce(down)
      .mockRejectedValueOnce(down)
      .mockRejectedValueOnce(down)
      .mockRejectedValueOnce(down)
      .mockResolvedValueOnce({ ...idleStatus("loading"), phase: "mmap", fraction: 0.5 })
      .mockResolvedValueOnce(idleStatus("loaded"));
    const { onLoaded } = await loading(onLoadProgress);
    await pass(2_000 + 7_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(4);
    expect(screen.queryByText("api restarting")).toBeNull();
    expect(onLoaded).not.toHaveBeenCalled();
    expect(streamSubjects()).not.toEqual([]);
    await pass(2_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(5);
    expect(screen.getByRole("status")).toHaveTextContent("mmap · 50%");
    await pass(2_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(6);
    expect(onLoaded).toHaveBeenCalledTimes(1);
  });

  it("keeps a settings wait running when a sampled read and its retries all fail", async () => {
    vi.useFakeTimers();
    const base = model();
    const onController = vi.fn();
    const onLoaded = vi.fn();
    const down = new Error("api restarting");
    const onLoadProgress = vi
      .fn()
      .mockResolvedValueOnce(idleStatus("loading"))
      .mockRejectedValueOnce(down)
      .mockRejectedValueOnce(down)
      .mockRejectedValueOnce(down)
      .mockRejectedValueOnce(down)
      .mockResolvedValueOnce(idleStatus("loading"))
      .mockResolvedValueOnce(idleStatus("loaded"));
    renderLive(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loaded: true, loadOptions: { ...base.loadOptions!, settings: {
          cache_type_kv: "q8_0", speculative_type: "off", gpu_memory_mode: "auto",
          llama_extra_args: ["--flash-attn", "on"],
        } } })}
        onLoad={vi.fn()} onUnload={vi.fn()} onLoadProgress={onLoadProgress}
        onLoaded={onLoaded} onController={onController}
      />,
    );
    let settled = false;
    const applied = onController.mock.lastCall![0].apply() as Promise<void>;
    const outcome = applied
      .then(() => "resolved", (error: Error) => error.message)
      .finally(() => { settled = true; });
    await pass(0);
    await pass(2_000 + 7_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(5);
    expect(settled).toBe(false);
    expect(onLoaded).not.toHaveBeenCalled();
    await pass(2_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(6);
    await pass(2_000);
    expect(onLoadProgress).toHaveBeenCalledTimes(7);
    expect(await outcome).toBe("resolved");
  });

  it("ends a load as failed when sampled reads keep failing past a restart's worth of time", async () => {
    const onLoadProgress = vi.fn().mockRejectedValue(new Error("studio unreachable"));
    const { onLoaded } = await loading(onLoadProgress);
    await pass(2_000 + 7_000);
    expect(screen.queryByText("studio unreachable")).toBeNull();
    // One sample cycle (a 2 s wait, then the read and its 1, 2 and 4 s retries) per step.
    for (let step = 0; step < 20; step += 1) await pass(9_000);
    expect(screen.getByText("studio unreachable")).toBeInTheDocument();
    expect(onLoaded).toHaveBeenCalledTimes(1);
    expect(streamSubjects()).toEqual([]);
  });

  it("ends a settings wait as failed when sampled reads keep failing past a restart's worth of time", async () => {
    vi.useFakeTimers();
    const base = model();
    const onController = vi.fn();
    const onLoadProgress = vi
      .fn()
      .mockResolvedValueOnce(idleStatus("loading"))
      .mockRejectedValue(new Error("studio unreachable"));
    renderLive(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loaded: true, loadOptions: { ...base.loadOptions!, settings: {
          cache_type_kv: "q8_0", speculative_type: "off", gpu_memory_mode: "auto",
          llama_extra_args: ["--flash-attn", "on"],
        } } })}
        onLoad={vi.fn()} onUnload={vi.fn()} onLoadProgress={onLoadProgress}
        onLoaded={vi.fn()} onController={onController}
      />,
    );
    let settled = false;
    const applied = onController.mock.lastCall![0].apply() as Promise<void>;
    const outcome = applied
      .then(() => "resolved", (error: Error) => error.message)
      .finally(() => { settled = true; });
    await pass(0);
    await pass(2_000 + 7_000);
    expect(settled).toBe(false);
    // One sample cycle (a 2 s wait, then the read and its 1, 2 and 4 s retries) per step.
    for (let step = 0; step < 20; step += 1) await pass(9_000);
    expect(settled).toBe(true);
    expect(await outcome).toBe("studio unreachable");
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
        onLoaded={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^unload$/i }));
    expect(await screen.findByText("server refused unload")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^unload$/i })).not.toBeDisabled();
  });
});

describe("StudioLoadForm remount on target change (PR 409 finding 1)", () => {
  it("resets prefill and stops following the old alias when the key changes", async () => {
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

    const { rerender } = renderLive(
      <StudioLoadForm
        key="ep:sh-alias-a"
        endpointId={ENDPOINT_ID}
        model={modelA}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
        onLoaded={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^load$/i }));
    await vi.waitFor(() =>
      expect(onLoad).toHaveBeenCalledWith(ENDPOINT_ID, "sh-alias-a", expect.anything()),
    );
    await endpointsChanged();
    expect(onLoadProgress).toHaveBeenCalledWith(ENDPOINT_ID, "sh-alias-a");
    const callsForAlias = (alias: string) =>
      onLoadProgress.mock.calls.filter((call) => call[1] === alias).length;
    const callsForAAfterFirstRead = callsForAlias("sh-alias-a");

    rerender(
      <StudioLoadForm
        key="ep:sh-alias-b"
        endpointId={ENDPOINT_ID}
        model={modelB}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
        onLoaded={vi.fn()}
      />,
    );

    expect(screen.getByLabelText(/context length/i)).toHaveValue(8192);
    expect(screen.getByLabelText(/lanes/i)).toHaveValue(2);

    await vi.advanceTimersByTimeAsync(6000);
    expect(streamSubjects()).toEqual([]);
    expect(callsForAlias("sh-alias-a")).toBe(callsForAAfterFirstRead);
  });
});

describe("StudioLoadForm progress race safety (PR 409 finding 5)", () => {
  it("discards a progress response that resolves after the form unmounted", async () => {
    vi.useFakeTimers();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    let resolveStale: ((status: StudioLoadStatus) => void) | null = null;
    const stale = new Promise<StudioLoadStatus>((resolve) => {
      resolveStale = resolve;
    });
    const onLoadProgress = vi.fn().mockReturnValue(stale);
    const onLoaded = vi.fn();

    const view = renderLive(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loaded: true })}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
        onLoaded={onLoaded}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^reload$/i }));
    await onLoad.mock.results[0]!.value;
    await endpointsChanged();
    expect(onLoadProgress).toHaveBeenCalledTimes(1);

    // Unload is disabled during a load, so a target switch (unmount) is how
    // the state moves on while the progress response is still pending.
    view.unmount();
    resolveStale!({ ...idleStatus("loading"), phase: "downloading", fraction: 0.2 });
    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(2000);

    expect(onLoadProgress).toHaveBeenCalledTimes(1);
    expect(onLoaded).not.toHaveBeenCalled();
  });
});

describe("StudioLoadForm progress retry (PR 409 round 2 finding 1)", () => {
  it("retries a failed progress read after 1 and 2 s, with no further change, and ends loaded", async () => {
    vi.useFakeTimers();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    const onLoadProgress = vi
      .fn()
      .mockRejectedValueOnce(new Error("network blip"))
      .mockRejectedValueOnce(new Error("network blip"))
      .mockResolvedValueOnce(idleStatus("loaded"));
    const onLoaded = vi.fn();

    renderLive(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
        onLoaded={onLoaded}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^load$/i }));
    await onLoad.mock.results[0]!.value;
    await endpointsChanged();
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(onLoadProgress).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });

    expect(onLoadProgress).toHaveBeenCalledTimes(3);
    expect(onLoaded).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it.each([false, true])("reconciles a failed standalone load (followed: %s) and retains edits", async (followed) => {
    vi.useFakeTimers();
    const failed = {...idleStatus("failed"), error: "requested Q8_0, actual Q4_K_M"};
    const onLoaded = vi.fn();
    const onLoad = vi.fn().mockResolvedValue(followed ? idleStatus("loading") : failed);
    renderLive(<StudioLoadForm endpointId={ENDPOINT_ID} model={model()}
      onLoad={onLoad} onUnload={vi.fn()} onLoadProgress={vi.fn().mockResolvedValue(failed)}
      onLoaded={onLoaded} />);
    fireEvent.change(screen.getByLabelText("GGUF variant"), {target: {value: "Q8_0"}});
    fireEvent.click(screen.getByRole("button", {name: /^load$/i}));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    if (followed) await endpointsChanged();
    expect(onLoaded).toHaveBeenCalledOnce();
    expect(screen.getByLabelText("GGUF variant")).toHaveValue("Q8_0");
    expect(screen.getByText(failed.error)).toBeVisible();
  });

  it("gives up after a read and three retries fail, and re-checks via onLoaded", async () => {
    vi.useFakeTimers();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    const onLoadProgress = vi.fn().mockRejectedValue(new Error("network blip"));
    const onLoaded = vi.fn();

    renderLive(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
        onLoaded={onLoaded}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^load$/i }));
    await onLoad.mock.results[0]!.value;
    await endpointsChanged();
    await act(async () => { await vi.advanceTimersByTimeAsync(7_000); });

    expect(onLoadProgress).toHaveBeenCalledTimes(4);
    expect(screen.getByText("network blip")).toBeInTheDocument();
    expect(onLoaded).toHaveBeenCalledTimes(1);

    // No fifth read once it has given up: the page no longer listens.
    await vi.advanceTimersByTimeAsync(2000);
    expect(streamSubjects()).toEqual([]);
    expect(onLoadProgress).toHaveBeenCalledTimes(4);
  });
});

describe("StudioLoadForm progress order", () => {
  it("never lets an older progress reply overwrite a newer one", async () => {
    vi.useFakeTimers();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    // Each read answers with what the server held when it was sent; the newest reply lands first.
    let server = 0.2;
    const pending: (() => void)[] = [];
    const onLoadProgress = vi.fn(() => {
      const fraction = server;
      return new Promise<StudioLoadStatus>((resolve) =>
        pending.push(() => resolve({ ...idleStatus("loading"), phase: "loading_weights", fraction })));
    });
    renderLive(
      <StudioLoadForm endpointId={ENDPOINT_ID} model={model()} onLoad={onLoad} onUnload={vi.fn()}
        onLoadProgress={onLoadProgress} onLoaded={vi.fn()} />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^load$/i }));
    await onLoad.mock.results[0]!.value;
    await endpointsChanged();
    server = 0.8;
    await endpointsChanged();
    for (let reply = 0; reply < 4 && pending.length > 0; reply += 1) {
      await act(async () => { pending.pop()!(); await vi.advanceTimersByTimeAsync(0); });
    }
    expect(screen.getByRole("status")).toHaveTextContent("80%");
  });
});

describe("StudioLoadForm settings wait", () => {
  it("drops its live subscription and rejects when the form unmounts mid-wait", async () => {
    vi.useFakeTimers();
    const base = model();
    const onController = vi.fn();
    const onLoadProgress = vi.fn().mockResolvedValue(idleStatus("loading"));
    const view = renderLive(<StudioLoadForm
      endpointId={ENDPOINT_ID}
      model={model({ loaded: true, loadOptions: { ...base.loadOptions!, settings: {
        cache_type_kv: "q8_0", speculative_type: "off", gpu_memory_mode: "auto",
        llama_extra_args: ["--flash-attn", "on"],
      } } })}
      onLoad={vi.fn()} onUnload={vi.fn()} onLoadProgress={onLoadProgress}
      onLoaded={vi.fn()} onController={onController}
    />);
    const applied = onController.mock.lastCall![0].apply() as Promise<void>;
    const outcome = applied.then(() => "resolved", (error: Error) => error.message);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(streamSubjects()[0]).toMatch(/^endpoints:/);
    view.rerender(<></>);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(streamSubjects()).toEqual([]);
    expect(await outcome).toBe("Settings editor changed during load.");
    expect(onLoadProgress).toHaveBeenCalledOnce();
  });

  it("opens no settings wait when the form unmounts before the first progress reply", async () => {
    vi.useFakeTimers();
    const base = model();
    const onController = vi.fn();
    let reply: (status: StudioLoadStatus) => void = () => undefined;
    const onLoadProgress = vi.fn(() => new Promise<StudioLoadStatus>((resolve) => { reply = resolve; }));
    const view = renderLive(<StudioLoadForm
      endpointId={ENDPOINT_ID}
      model={model({ loaded: true, loadOptions: { ...base.loadOptions!, settings: {
        cache_type_kv: "q8_0", speculative_type: "off", gpu_memory_mode: "auto",
        llama_extra_args: ["--flash-attn", "on"],
      } } })}
      onLoad={vi.fn()} onUnload={vi.fn()} onLoadProgress={onLoadProgress}
      onLoaded={vi.fn()} onController={onController}
    />);
    const applied = onController.mock.lastCall![0].apply() as Promise<void>;
    const outcome = applied.then(() => "resolved", (error: Error) => error.message);
    view.rerender(<></>);
    await act(async () => { reply(idleStatus("loading")); await vi.advanceTimersByTimeAsync(0); });
    expect(streamSubjects()).toEqual([]);
    expect(await outcome).toBe("Settings editor changed during load.");
    expect(onLoadProgress).toHaveBeenCalledOnce();
  });

  it("does not reconcile a superseded form when a failed read's retry lands after unmount", async () => {
    vi.useFakeTimers();
    const base = model();
    const onController = vi.fn();
    const onLoaded = vi.fn();
    const onLoadProgress = vi.fn()
      .mockResolvedValueOnce(idleStatus("loading"))
      .mockRejectedValueOnce(new Error("progress read failed"));
    const view = renderLive(<StudioLoadForm
      endpointId={ENDPOINT_ID}
      model={model({ loaded: true, loadOptions: { ...base.loadOptions!, settings: {
        cache_type_kv: "q8_0", speculative_type: "off", gpu_memory_mode: "auto",
        llama_extra_args: ["--flash-attn", "on"],
      } } })}
      onLoad={vi.fn()} onUnload={vi.fn()} onLoadProgress={onLoadProgress}
      onLoaded={onLoaded} onController={onController}
    />);
    const applied = onController.mock.lastCall![0].apply() as Promise<void>;
    const outcome = applied.then(() => "resolved", (error: Error) => error.message);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    await act(async () => { markReady(); await vi.advanceTimersByTimeAsync(0); });
    expect(onLoadProgress).toHaveBeenCalledTimes(2);
    view.rerender(<></>);
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(await outcome).toBe("Settings editor changed during load.");
    expect(onLoaded).not.toHaveBeenCalled();
  });
});

describe("StudioLoadForm idle progress (PR 409 round 2 finding 2)", () => {
  it("shows the endpoint verification failure after terminal load progress", async () => {
    vi.useFakeTimers();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    const onLoadProgress = vi.fn().mockResolvedValue(idleStatus("loaded"));
    const onLoaded = vi.fn().mockRejectedValue(new Error("Could not read the Studio endpoint."));

    renderLive(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
        onLoaded={onLoaded}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^load$/i }));
    await onLoad.mock.results[0]!.value;
    await endpointsChanged();

    expect(screen.getByText("Could not read the Studio endpoint.")).toBeVisible();
    expect(streamSubjects()).toEqual([]);
    expect(onLoadProgress).toHaveBeenCalledOnce();
    expect(onLoaded).toHaveBeenCalledOnce();
  });

  it("treats idle as terminal, stops listening, and renders a message", async () => {
    vi.useFakeTimers();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    const onLoadProgress = vi.fn().mockResolvedValue(idleStatus("idle"));
    const onLoaded = vi.fn();

    renderLive(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
        onLoaded={onLoaded}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^load$/i }));
    await onLoad.mock.results[0]!.value;
    await endpointsChanged();

    expect(onLoadProgress).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/no longer tracked/i)).toBeInTheDocument();
    expect(onLoaded).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(4000);
    expect(streamSubjects()).toEqual([]);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
  });
});

describe("StudioLoadForm submit race (PR 409 round 2 finding 3)", () => {
  it("disables Load and Unload while the initial load POST is pending", async () => {
    let resolveLoad: ((status: StudioLoadStatus) => void) | null = null;
    const pending = new Promise<StudioLoadStatus>((resolve) => {
      resolveLoad = resolve;
    });
    const onLoad = vi.fn().mockReturnValue(pending);

    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loaded: true })}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
        onLoaded={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^reload$/i }));
    await waitFor(() => expect(onLoad).toHaveBeenCalled());

    expect(screen.getByRole("button", { name: /^reload$/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /^unload$/i })).toBeDisabled();

    resolveLoad!(idleStatus("loaded"));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /^reload$/i })).not.toBeDisabled(),
    );
  });
});

describe("StudioLoadForm unavailable action (PR 409 round 2 finding 4)", () => {
  it("treats onLoad resolving undefined as unavailable, without throwing or polling", async () => {
    const onLoad = vi.fn().mockResolvedValue(undefined);
    const onLoadProgress = vi.fn();

    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
        onLoaded={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^load$/i }));
    expect(await screen.findByText(/not available in this view/i)).toBeInTheDocument();
    expect(onLoadProgress).not.toHaveBeenCalled();
  });

  it("treats a progress read resolving undefined as unavailable and stops listening", async () => {
    vi.useFakeTimers();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    const onLoadProgress = vi.fn().mockResolvedValue(undefined);

    renderLive(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
        onLoaded={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^load$/i }));
    await onLoad.mock.results[0]!.value;
    await endpointsChanged();

    expect(screen.getByText(/not available in this view/i)).toBeInTheDocument();
    await vi.advanceTimersByTimeAsync(4000);
    expect(streamSubjects()).toEqual([]);
    expect(onLoadProgress).toHaveBeenCalledTimes(1);
  });
});

describe("StudioLoadForm load/unload exclusion (PR 409 round 3)", () => {
  it("disables Load while an unload is pending", async () => {
    let releaseUnload: () => void = () => {};
    const onUnload = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          releaseUnload = resolve;
        }),
    );
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loaded: true })}
        onLoad={vi.fn()}
        onUnload={onUnload}
        onLoadProgress={vi.fn()}
        onLoaded={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^unload$/i }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /^reload$/i })).toBeDisabled(),
    );
    releaseUnload();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /^reload$/i })).not.toBeDisabled(),
    );
  });

  it("a load response arriving after unmount starts no live wait", async () => {
    vi.useFakeTimers();
    let releaseLoad: (status: StudioLoadStatus) => void = () => {};
    const onLoad = vi.fn(
      () =>
        new Promise<StudioLoadStatus>((resolve) => {
          releaseLoad = resolve;
        }),
    );
    const onLoadProgress = vi.fn().mockResolvedValue(idleStatus("loading"));
    const view = renderLive(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
        onLoaded={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^load$/i }));
    // Unload is disabled while the POST is pending, so unmount (a target
    // switch or navigation) is the reachable way for the reply to arrive late.
    view.unmount();
    releaseLoad(idleStatus("loading"));
    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(2000);
    expect(streamSubjects()).toEqual([]);
    expect(onLoadProgress).not.toHaveBeenCalled();
  });
});

describe("StudioLoadForm reload guards (PR 409 round 4)", () => {
  it("reports active load state through onActiveChange", async () => {
    vi.useFakeTimers();
    const onActiveChange = vi.fn();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    const onLoadProgress = vi.fn().mockResolvedValue(idleStatus("loaded"));
    renderLive(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loaded: true })}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={onLoadProgress}
        onLoaded={vi.fn()}
        onActiveChange={onActiveChange}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^reload$/i }));
    // act() flushes React's scheduled re-render, which fake timers never reach.
    await act(async () => {
      await onLoad.mock.results[0]!.value;
    });
    expect(onActiveChange).toHaveBeenLastCalledWith(true);
    await endpointsChanged();
    expect(onActiveChange).toHaveBeenLastCalledWith(false);
  });

  it("disables Unload while a reload is in progress", async () => {
    vi.useFakeTimers();
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loading"));
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loaded: true })}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn().mockResolvedValue(idleStatus("loading"))}
        onLoaded={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^reload$/i }));
    await onLoad.mock.results[0]!.value;
    await vi.advanceTimersByTimeAsync(0);
    expect(screen.getByRole("button", { name: /^unload$/i })).toBeDisabled();
  });

  it("refuses more than 32 extra args or an entry over 200 characters", () => {
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={vi.fn()}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
        onLoaded={vi.fn()}
      />,
    );
    const args = screen.getByLabelText(/extra arguments/i);
    fireEvent.change(args, {
      target: { value: Array.from({ length: 33 }, (_, i) => `--flag${i}`).join("\n") },
    });
    expect(screen.getByRole("button", { name: /^load$/i })).toBeDisabled();
    expect(screen.getByText(/at most 32/i)).toBeInTheDocument();
    fireEvent.change(args, { target: { value: "--x=" + "a".repeat(200) } });
    expect(screen.getByRole("button", { name: /^load$/i })).toBeDisabled();
    fireEvent.change(args, { target: { value: "--x=" + "a".repeat(196) } });
    expect(screen.getByRole("button", { name: /^load$/i })).not.toBeDisabled();
  });
});

describe("StudioLoadForm field help", () => {
  /** Renders the form for the default Studio model. */
  function renderForm() {
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={vi.fn()}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
        onLoaded={vi.fn()}
      />,
    );
  }
  /** The text of the help card behind a field's "?". */
  const help = (label: string) => {
    const button = screen.getByRole("button", { name: `About ${label}` });
    return document.getElementById(button.getAttribute("aria-describedby") ?? "")
      ?.textContent;
  };

  it("explains every field of the form", () => {
    renderForm();
    for (const label of [
      "Context length",
      "Lanes",
      "GGUF variant",
      "KV cache type",
      "Speculative decoding",
      "GPU memory mode",
      "Extra arguments",
    ]) {
      expect(help(label)).toBeTruthy();
      expect(screen.getByLabelText(label)).toBeTruthy();
    }
    expect(help("Lanes")).toContain("1 to 64");
    expect(screen.getByText(/^native max [\d,]+$/)).toBeTruthy();
    expect(help("GPU memory mode")).toContain("auto");
  });

  it("says the lanes share the context length", () => {
    renderForm();
    expect(help("Lanes")).toContain("share one context length");
    expect(help("Lanes")).toContain("take turns");
  });

  it("names each field, its input and its help from the one help row", () => {
    renderForm();
    for (const row of Object.values(STUDIO_LOAD_HELP)) {
      expect(screen.getByLabelText(row.label)).toBeTruthy();
      expect(screen.getByRole("button", { name: `About ${row.label}` })).toBeTruthy();
      expect(help(row.label)).toContain(row.what);
    }
  });

  it("does not point at a native max the form is not showing", () => {
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model({ loadOptions: null })}
        onLoad={vi.fn()}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
        onLoaded={vi.fn()}
      />,
    );
    expect(screen.queryByText(/^native max [\d,]+$/)).toBeNull();
    expect(help("Context length")).toContain("1024 or more");
    expect(help("Context length")).not.toContain("below");
  });

  it("says where sampling goes, since a sampling flag here does not reach a run", () => {
    renderForm();
    expect(help("Extra arguments")).toContain("Sampling");
    expect(help("Extra arguments")).toContain("one per line");
  });

  it("suggests the values a field accepts while keeping it free text", () => {
    renderForm();
    /** The values a field suggests, or none when it has no list. */
    const listed = (label: string) => {
      const input = screen.getByLabelText(label) as HTMLInputElement;
      const list = document.getElementById(input.getAttribute("list") ?? "");
      return Array.from(list?.querySelectorAll("option") ?? []).map(
        (option) => option.value,
      );
    };
    expect(listed("GPU memory mode")).toEqual(["auto", "manual"]);
    expect(listed("KV cache type")).toContain("q8_0");
    expect(listed("Speculative decoding")).toContain("off");
    expect(screen.getByLabelText("Context length").getAttribute("list")).toBeNull();
  });

  it("sends a value the suggestions do not list", async () => {
    const onLoad = vi.fn().mockResolvedValue(idleStatus("loaded"));
    render(
      <StudioLoadForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
        onLoaded={vi.fn()}
      />,
    );
    /** Types a value into the field with this label. */
    const type = (label: string, value: string) =>
      fireEvent.change(screen.getByLabelText(label), { target: { value } });
    type("KV cache type", "q6_k");
    type("Speculative decoding", "ngram-map");
    type("GPU memory mode", "custom");
    fireEvent.click(screen.getByRole("button", { name: /load/i }));
    await waitFor(() => expect(onLoad).toHaveBeenCalled());
    expect(onLoad.mock.calls[0][2]).toMatchObject({
      cacheTypeKv: "q6_k",
      speculativeType: "ngram-map",
      gpuMemoryMode: "custom",
    });
  });
});

describe("saved requests with observed load settings", () => {
  it("keeps an explicit clear across refreshes without overwriting an unsent edit", () => {
    const base = model();
    const requested = {
      contextLength: 128000, lanes: 1, ggufVariant: "UD-IQ1_M",
      cacheTypeKv: null, speculativeType: null, gpuMemoryMode: null, llamaExtraArgs: [],
    };
    const callbacks = {
      onLoad: vi.fn(), onUnload: vi.fn(), onLoadProgress: vi.fn(), onLoaded: vi.fn(),
    };
    /** A refresh reports optional values independently of the saved request. */
    const subject = (kv: string) => model({
      loadOptions: { ...base.loadOptions!, requested, settings: { cache_type_kv: kv } },
    });
    const { rerender } = render(
      <StudioLoadForm endpointId={ENDPOINT_ID} model={subject("q8_0")} {...callbacks} />,
    );
    expect(screen.getByLabelText("KV cache type")).toHaveValue("");
    expect(screen.getByLabelText("Context length")).toHaveValue(128000);
    fireEvent.change(screen.getByLabelText("KV cache type"), { target: { value: "f16" } });
    rerender(<StudioLoadForm endpointId={ENDPOINT_ID} model={subject("q4_0")} {...callbacks} />);
    expect(screen.getByLabelText("KV cache type")).toHaveValue("f16");
    expect(screen.getByLabelText("Context length")).toHaveValue(128000);
  });

  it("verifies clean observed optional settings without reloading", async () => {
    const base = model();
    const onLoad = vi.fn();
    const onController = vi.fn();
    const onLoadProgress = vi.fn().mockResolvedValue(idleStatus("loaded"));
    render(<StudioLoadForm
      endpointId={ENDPOINT_ID}
      model={model({ loaded: true, loadOptions: { ...base.loadOptions!, settings: {
        cache_type_kv: "q8_0", speculative_type: "off", gpu_memory_mode: "auto",
        llama_extra_args: ["--flash-attn", "on"],
      } } })}
      onLoad={onLoad} onUnload={vi.fn()} onLoadProgress={onLoadProgress}
      onLoaded={vi.fn()} onController={onController}
    />);
    const controller = onController.mock.lastCall![0];
    expect(controller.dirty).toBe(false);
    await act(async () => { await controller.apply(); });
    expect(onLoad).not.toHaveBeenCalled();
    expect(onLoadProgress).toHaveBeenCalledOnce();
  });
});
