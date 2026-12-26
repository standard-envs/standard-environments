import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { EndpointModel, SamplingField } from "@/contracts";

import { ModelSamplingForm } from "./model-sampling-form";
import { ModelSettingsForm } from "./model-settings-form";

const ENDPOINT_ID = "1a2b3c4d-0000-4000-8000-000000000001";
const ALIAS = "sh-1a2b3c4d-qwen-qwen3.8-27b";

// The three rows the API returns today (services/api routers/endpoints.py).
const FIELDS: readonly SamplingField[] = [
  {
    name: "temperature",
    label: "Temperature",
    description:
      "How random each token choice is: 0 always picks the likeliest and higher is more varied. Common values are 0.2 to 1.",
    kind: "float",
    minimum: 0,
    maximum: 2,
    exclusiveMinimum: false,
    protocols: ["openai_compatible", "anthropic_compatible"],
  },
  {
    name: "top_p",
    label: "Top-p",
    description:
      "Keep only the likeliest tokens that together cover this share of probability; lower is more focused. Common values are 0.9 to 1.",
    kind: "float",
    minimum: 0,
    maximum: 1,
    exclusiveMinimum: true,
    protocols: ["openai_compatible", "anthropic_compatible"],
  },
  {
    name: "top_k",
    label: "Top-k",
    description:
      "Keep only this many likeliest tokens; lower is more focused and 0 turns it off. Common values are 20 to 100.",
    kind: "int",
    minimum: 0,
    maximum: 2147483647,
    exclusiveMinimum: false,
    protocols: ["openai_compatible"],
  },
];

function model(overrides: Partial<EndpointModel> = {}): EndpointModel {
  return {
    modelId: "qwen/qwen3.8-27b",
    displayName: "Qwen 3.8 27B",
    gatewayAlias: ALIAS,
    harborModelName: `openai/${ALIAS}`,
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
    loadOptions: null,
    sampling: null,
    samplingFields: FIELDS,
    ...overrides,
  };
}

function type(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label, { exact: false }), {
    target: { value },
  });
}

describe("ModelSamplingForm", () => {
  it("renders one field per registry row, so a new row needs no web change", () => {
    const extra: SamplingField = {
      name: "min_p",
      label: "Min-p",
      description: "Drop tokens below this share of the likeliest one.",
      kind: "float",
      minimum: 0,
      maximum: 1,
      exclusiveMinimum: false,
      protocols: ["openai_compatible"],
    };
    render(
      <ModelSamplingForm
        endpointId={ENDPOINT_ID}
        model={model({ samplingFields: [...FIELDS, extra] })}
        onSave={vi.fn()}
      />,
    );
    for (const label of ["Temperature", "Top-p", "Top-k", "Min-p"]) {
      expect(screen.getByLabelText(label, { exact: false })).toBeTruthy();
    }
    // The fourth field wraps to the first column, so only the third column's card opens leftward.
    /** Which edge a field's help card lines up with. */
    const side = (label: string) => {
      const button = screen.getByRole("button", { name: `About ${label}` });
      const card = document.getElementById(button.getAttribute("aria-describedby") ?? "");
      return card?.classList.contains("right-0") ? "right" : "left";
    };
    expect(["Temperature", "Top-p", "Top-k", "Min-p"].map(side)).toEqual([
      "left",
      "left",
      "right",
      "left",
    ]);
  });

  // The row the API adds for a model whose server reports a thinking switch.
  const REASONING: SamplingField = {
    name: "reasoning",
    label: "Reasoning",
    description:
      "Whether the model thinks before it answers. Off is faster and uses fewer tokens; on usually solves harder tasks.",
    kind: "choice",
    minimum: 0,
    maximum: null,
    exclusiveMinimum: false,
    protocols: ["openai_compatible", "anthropic_compatible"],
    choices: ["on", "off"],
  };

  it("offers the server's reasoning choices and saves the one picked", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(
      <ModelSamplingForm
        endpointId={ENDPOINT_ID}
        model={model({
          sampling: { reasoning: "on" },
          samplingFields: [...FIELDS, REASONING],
        })}
        onSave={onSave}
      />,
    );
    const select = screen.getByLabelText("Reasoning", { exact: false }) as HTMLSelectElement;
    expect(select.value).toBe("on");
    expect([...select.options].map((option) => option.value)).toEqual(["on", "off"]);
    expect(screen.getByRole("button", { name: "Save sampling" })).toHaveProperty(
      "disabled",
      true,
    );

    fireEvent.change(select, { target: { value: "off" } });
    fireEvent.click(screen.getByRole("button", { name: "Save sampling" }));

    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith(ENDPOINT_ID, ALIAS, {
        temperature: null,
        top_p: null,
        top_k: null,
        reasoning: "off",
      }),
    );
  });

  it("shows reasoning as fixed when the model's template cannot switch it", () => {
    render(
      <ModelSamplingForm
        endpointId={ENDPOINT_ID}
        model={model({
          sampling: { reasoning: "on" },
          samplingFields: [{ ...REASONING, choices: ["on"] }],
        })}
        onSave={vi.fn()}
      />,
    );
    const select = screen.getByLabelText("Reasoning", { exact: false }) as HTMLSelectElement;
    expect(select.value).toBe("on");
    expect(select.disabled).toBe(true);
    expect(screen.getByText("fixed by this model")).toBeTruthy();
  });

  it("saves the typed values and sends a blank field as null", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(<ModelSamplingForm endpointId={ENDPOINT_ID} model={model()} onSave={onSave} />);
    type("Temperature", "0.6");
    type("Top-p", "0.95");
    fireEvent.click(screen.getByRole("button", { name: "Save sampling" }));
    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith(ENDPOINT_ID, ALIAS, {
        temperature: 0.6,
        top_p: 0.95,
        top_k: null,
      }),
    );
  });

  it("shows the model's saved values and clears one by blanking it", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(
      <ModelSamplingForm
        endpointId={ENDPOINT_ID}
        model={model({ sampling: { temperature: 0.6, top_k: 20 } })}
        onSave={onSave}
      />,
    );
    const temperature = screen.getByLabelText("Temperature", { exact: false });
    expect((temperature as HTMLInputElement).value).toBe("0.6");
    expect(screen.getByRole("button", { name: "Save sampling" })).toHaveProperty(
      "disabled",
      true,
    );
    type("Temperature", "");
    fireEvent.click(screen.getByRole("button", { name: "Save sampling" }));
    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith(ENDPOINT_ID, ALIAS, {
        temperature: null,
        top_p: null,
        top_k: 20,
      }),
    );
  });

  it("shows Save as a button, and as the form's main action once there is an edit to save", () => {
    render(
      <ModelSamplingForm endpointId={ENDPOINT_ID} model={model()} onSave={vi.fn()} />,
    );
    const save = () => screen.getByRole("button", { name: "Save sampling" });
    // Bordered even with nothing to save, so it never reads as a label.
    expect(save()).toHaveClass("border-border");
    expect(save()).not.toHaveClass("bg-accent");

    type("Temperature", "0.7");

    expect(save()).toHaveProperty("disabled", false);
    expect(save()).toHaveClass("bg-accent");
  });

  it("shows a refused value's reason as an error, not as help text", () => {
    render(
      <ModelSamplingForm endpointId={ENDPOINT_ID} model={model()} onSave={vi.fn()} />,
    );
    expect(screen.getByRole("status")).not.toHaveClass("text-err");

    type("Temperature", "2.5");

    expect(screen.getByRole("status")).toHaveTextContent("Temperature must be 0 to 2");
    expect(screen.getByRole("status")).toHaveClass("text-err");
  });

  it.each([
    ["Temperature", "2.5", "Temperature must be 0 to 2"],
    ["Top-p", "0", "Top-p must be above 0, up to 1"],
    ["Top-k", "1.5", "Top-k must be a whole number"],
    ["Top-k", "-1", "Top-k must be 0 or more"],
    ["Top-k", "2147483648", "Top-k must be 2147483647 or less"],
    ["Temperature", "warm", "Temperature must be a number"],
  ])("refuses %s %s with its range and does not save", (label, value, message) => {
    const onSave = vi.fn();
    render(<ModelSamplingForm endpointId={ENDPOINT_ID} model={model()} onSave={onSave} />);
    type(label, value);
    expect(screen.getByRole("status").textContent).toBe(message);
    const save = screen.getByRole("button", { name: "Save sampling" });
    expect(save).toHaveProperty("disabled", true);
    fireEvent.submit(screen.getByRole("form"));
    expect(onSave).not.toHaveBeenCalled();
  });

  it("explains each field in its help and says top-k is not applied on the Anthropic protocol", () => {
    render(<ModelSamplingForm endpointId={ENDPOINT_ID} model={model()} onSave={vi.fn()} />);
    /** The text of the help card behind a field's "?". */
    const help = (label: string) => {
      const button = screen.getByRole("button", { name: `About ${label}` });
      return document.getElementById(button.getAttribute("aria-describedby") ?? "")
        ?.textContent;
    };
    expect(help("Temperature")).toContain("higher is more varied");
    expect(help("Temperature")).toContain("a number from 0 to 2");
    expect(help("Temperature")).not.toContain("Anthropic");
    expect(help("Top-p")).toContain("a number above 0, up to 1");
    expect(help("Top-k")).toContain("a whole number, 0 or more");
    expect(help("Top-k")).toContain("such as Claude Code");
  });

  it("shows each field's range beside it without the storage cap", () => {
    render(<ModelSamplingForm endpointId={ENDPOINT_ID} model={model()} onSave={vi.fn()} />);
    /** The range text shown under a field's input. */
    const range = (label: string) => {
      const input = screen.getByLabelText(label);
      return document.getElementById(input.getAttribute("aria-describedby") ?? "")
        ?.textContent;
    };
    expect(range("Temperature")).toBe("0 to 2");
    expect(range("Top-k")).toBe("0 or more");
  });

  it("shows the server's refusal and keeps what was typed", async () => {
    const onSave = vi
      .fn()
      .mockRejectedValue(new Error("1 unfinished run(s) on Qwen 3.8 27B froze its current sampling"));
    render(<ModelSamplingForm endpointId={ENDPOINT_ID} model={model()} onSave={onSave} />);
    type("Temperature", "0.6");
    fireEvent.click(screen.getByRole("button", { name: "Save sampling" }));
    await waitFor(() =>
      expect(screen.getByRole("status").textContent).toContain("unfinished run"),
    );
    const temperature = screen.getByLabelText("Temperature", { exact: false });
    expect((temperature as HTMLInputElement).value).toBe("0.6");
  });

  it("reports unsaved and in-flight edits so a launch can wait for the save", async () => {
    let finish: () => void = () => {};
    const onSave = vi.fn(
      () => new Promise<void>((resolve) => { finish = resolve; }),
    );
    const pending = vi.fn();
    render(
      <ModelSamplingForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onSave={onSave}
        onPendingChange={pending}
      />,
    );
    // Each form reports under its own id, so two forms on one model stay apart.
    const formId = expect.any(String);
    expect(pending).toHaveBeenLastCalledWith(false, formId);
    type("Temperature", "0.6");
    expect(pending).toHaveBeenLastCalledWith(true, formId);
    fireEvent.click(screen.getByRole("button", { name: "Save sampling" }));
    // Still pending while the save is in flight, though the edit is submitted.
    expect(pending).toHaveBeenLastCalledWith(true, formId);
    finish();
    await waitFor(() => expect(pending).toHaveBeenLastCalledWith(false, formId));
    expect(new Set(pending.mock.calls.map((call) => call[1])).size).toBe(1);
  });

  it("renders nothing for a model whose read carries no registry rows", () => {
    const { container } = render(
      <ModelSamplingForm
        endpointId={ENDPOINT_ID}
        model={model({ samplingFields: [] })}
        onSave={vi.fn()}
      />,
    );
    expect(container.firstChild).toBeNull();
  });

  it("calls onSaveFailed once on save or load failure, preserving edits and the original error", async () => {
    const onSave = vi.fn(async () => {
      throw new Error("sampling 404");
    });
    const onSaveFailed = vi.fn(async () => {
      throw new Error("refresh 500");
    });
    render(
      <ModelSamplingForm
        endpointId={ENDPOINT_ID}
        model={model()}
        onSave={onSave}
        onSaveFailed={onSaveFailed}
      />,
    );
    type("Temperature", "0.3");
    fireEvent.click(screen.getByRole("button", { name: "Save sampling" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("sampling 404"));
    expect(onSaveFailed).toHaveBeenCalledTimes(1);
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText("Temperature")).toHaveValue("0.3");
  });
});

describe("ModelSettingsForm failure refresh deduplication", /** Avoids duplicate onLoaded calls across sampling and load failures. */ () => {
  /** Build a Studio model carrying loaded `loadOptions` for `ModelSettingsForm` tests. */
  const studioModel = () => model({
    loaded: true,
    contextLength: 32768,
    parallelSlots: 1,
    loadOptions: {
      requested: null,
      nativeContextLength: 131072,
      contextLength: 32768,
      parallelSlots: 1,
      ggufVariant: "Q4_K_M",
      speculativeDecoding: false,
      serverBuild: "b5000",
      settings: {},
    },
  });

  it("refreshes once when POST load rejects, and preserves the load error when refresh rejects", async () => {
    const onSave = vi.fn(async () => undefined);
    const onLoad = vi.fn(async () => {
      throw new Error("Model alias missing");
    });
    const onLoaded = vi.fn(async () => {
      throw new Error("detail 500");
    });
    render(
      <ModelSettingsForm
        endpointId={ENDPOINT_ID}
        model={studioModel()}
        onSave={onSave}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
        onLoaded={onLoaded}
      />,
    );
    type("Temperature", "0.3");
    fireEvent.change(screen.getByLabelText("Context length"), { target: { value: "65536" } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Model alias missing"));
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(onLoad).toHaveBeenCalledTimes(1);
    expect(onLoaded).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText("Temperature")).toHaveValue("0.3");
  });

  it("does not call onLoaded a second time when StudioLoadForm already refreshed on failed state", async () => {
    const onSave = vi.fn(async () => undefined);
    const onLoad = vi.fn(async () => ({
      state: "failed" as const,
      phase: null,
      fraction: null,
      bytesLoaded: null,
      bytesTotal: null,
      error: "OOM during load",
      startedAt: null,
    }));
    const onLoaded = vi.fn(async () => undefined);
    render(
      <ModelSettingsForm
        endpointId={ENDPOINT_ID}
        model={studioModel()}
        onSave={onSave}
        onLoad={onLoad}
        onUnload={vi.fn()}
        onLoadProgress={vi.fn()}
        onLoaded={onLoaded}
      />,
    );
    type("Temperature", "0.3");
    fireEvent.change(screen.getByLabelText("Context length"), { target: { value: "65536" } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("OOM during load"));
    expect(onLoaded).toHaveBeenCalledTimes(1);
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(onLoad).toHaveBeenCalledTimes(1);
  });
});
