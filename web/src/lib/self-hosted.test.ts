import { describe, expect, expectTypeOf, it } from "vitest";

import type { EndpointModel, EndpointStatus, ModelEndpoint } from "@/contracts";

import {
  needsQuantization,
  capabilityChips,
  configurationModelLabel,
  displayModelName,
  findStudioLoadModel,
  isSelfHostedAlias,
  lastSeenNote,
  probeReasonLabel,
  selfHostedSourceLabel,
  serverKindLabel,
  statusPresentation,
} from "./self-hosted";

function model(overrides: Partial<EndpointModel> = {}): EndpointModel {
  return {
    modelId: "qwen/qwen3.8-27b",
    displayName: "Qwen 3.8 27B",
    gatewayAlias: "sh-1a2b3c4d-qwen-qwen3.8-27b",
    harborModelName: "openai/sh-1a2b3c4d-qwen-qwen3.8-27b",
    supportsTools: null,
    supportsVision: null,
    supportsReasoning: null,
    reasoningEfforts: null,
    defaultReasoningEffort: null,
    contextLength: null,
    loaded: null,
    modelFormat: null,
    quantization: null,
    declaredQuantization: null,
    quantizationSource: null,
    trainingContextLength: null,
    parameterCount: null,
    sizeBytes: null,
    parallelSlots: null,
    speculativeDecoding: null,
    serverBuild: null,
    judgeCertified: false,
    seenAt: "2026-09-02T10:00:00Z",
    loadOptions: null,
    ...overrides,
  };
}

describe("isSelfHostedAlias", () => {
  it("matches the server's slash-free alias shape and nothing else", () => {
    expect(isSelfHostedAlias("sh-1a2b3c4d-qwen-qwen3.8-27b")).toBe(true);
    expect(isSelfHostedAlias("sh-1a2b3c4d-gemma-4-2b-0b1c")).toBe(true);
    expect(isSelfHostedAlias("openrouter/openai/gpt-4.1")).toBe(false);
    expect(isSelfHostedAlias("sh-1a2b3c4d-Qwen")).toBe(false);
    expect(isSelfHostedAlias("sh-xyz-model")).toBe(false);
    expect(isSelfHostedAlias("")).toBe(false);
  });
});

describe("capabilityChips", () => {
  it("renders nothing for a capability the server did not report", () => {
    expect(capabilityChips(model())).toEqual([]);
  });

  it("names what the server reported, including a false loaded state", () => {
    const chips = capabilityChips(
      model({
        supportsTools: true,
        supportsVision: false,
        supportsReasoning: true,
        contextLength: 40553,
        loaded: false,
      }),
    ).map((chip) => chip.label);
    expect(chips).toEqual(["tools", "reasoning", "40,553 ctx", "not loaded"]);
  });

  it("lists the effort tiers the server stated on the reasoning chip", () => {
    // Studio's recorded /v1/status (v1_status_loaded.json) states four tiers.
    const chips = capabilityChips(
      model({
        supportsReasoning: true,
        reasoningEfforts: ["low", "medium", "high", "xhigh"],
      }),
    ).map((chip) => chip.label);
    expect(chips).toEqual(["reasoning: low · medium · high · xhigh"]);
  });

  it("shows reproducibility metadata reported by a loaded GGUF server", () => {
    const chips = capabilityChips(
      model({
        modelFormat: "gguf",
        quantization: "UD-IQ1_M",
        parameterCount: 176943899520,
        sizeBytes: 74527731200,
        contextLength: 128512,
        trainingContextLength: 262144,
        parallelSlots: 4,
        speculativeDecoding: true,
        serverBuild: "b10840-58670d128",
        loaded: true,
      }),
    ).map((chip) => chip.label);
    expect(chips).toEqual([
      "GGUF",
      "UD-IQ1_M",
      "176.9B params",
      "74.5 GB",
      "128,512 ctx",
      "262,144 train ctx",
      "4 slots",
      "speculative",
      "llama.cpp b10840-58670d128",
      "loaded",
    ]);
  });

  it("does not demand a quantization when the probe names a non-GGUF format", () => {
    // PR 400 r4: mirrors the API's gguf_format(): the probed format outranks an id hint.
    expect(
      needsQuantization(
        model({ modelId: "team/Qwen3-GGUF-Reupload", modelFormat: "safetensors" }),
      ),
    ).toBe(false);
    expect(
      needsQuantization(model({ modelId: "team/Qwen3-MLX-4bit", modelFormat: null })),
    ).toBe(false);
    expect(
      needsQuantization(model({ modelId: "unsloth/Qwen-GGUF", modelFormat: null })),
    ).toBe(true);
  });

  it("warns when a GGUF model has no exact quantization", () => {
    const chips = capabilityChips(
      model({ modelId: "unsloth/Qwen-GGUF", modelFormat: "gguf" }),
    );
    expect(chips).toContainEqual({
      label: "quantization required to run",
      tone: "warn",
    });
  });
});

describe("presentation tables", () => {
  it("reads unknown server kinds under their own id", () => {
    expect(serverKindLabel("lmstudio")).toBe("LM Studio");
    expect(serverKindLabel("sglang")).toBe("sglang");
    expect(serverKindLabel(undefined)).toBe("not probed yet");
  });

  it("keeps a pending endpoint a warning, not an error", () => {
    expect(statusPresentation("pending").tone).toBe("warn");
    expect(statusPresentation("disconnected").tone).toBe("err");
    expect(statusPresentation("connected").tone).toBe("ok");
  });

  it("calls an unrecognised status unknown rather than pending", () => {
    expect(statusPresentation("quarantined" as EndpointStatus)).toEqual({
      label: "unknown",
      tone: "neutral",
    });
    expect(statusPresentation("unknown").label).toBe("unknown");
  });

  it("puts a probe failure reason in words and passes an unknown one through", () => {
    expect(probeReasonLabel("provider_unavailable")).toBe(
      "the server could not be reached",
    );
    expect(probeReasonLabel("connector_replaced")).toBe(
      "the connector was replaced during the probe; refresh again",
    );
    expect(probeReasonLabel("credential_unusable", false)).toBe(
      "the server requires authentication; no server token is stored",
    );
    expect(probeReasonLabel("credential_unusable", true)).toBe(
      "the stored server token was refused",
    );
    expect(probeReasonLabel("solar_flare")).toBe("solar_flare");
  });

  it("floors the last-seen note and stays silent when never seen", () => {
    const now = Date.parse("2026-09-02T12:00:00Z");
    expect(lastSeenNote(undefined, now)).toBeNull();
    expect(lastSeenNote("2026-09-02T11:59:30Z", now)).toBe("seen just now");
    expect(lastSeenNote("2026-09-02T11:35:00Z", now)).toBe("seen 25 min ago");
    expect(lastSeenNote("2026-09-02T09:00:00Z", now)).toBe("seen 3 h ago");
    expect(lastSeenNote("2026-08-28T12:00:00Z", now)).toBe("seen 5 days ago");
  });
});

describe("findStudioLoadModel", () => {
  function endpointWith(gatewayAlias: string, loadOptions: EndpointModel["loadOptions"]): ModelEndpoint {
    return {
      id: "1a2b3c4d-0000-4000-8000-000000000001",
      label: "studio box",
      access: "relay",
      hasUpstreamKey: true,
      anthropicDialect: true,
      status: "connected",
      createdAt: "2026-09-02T10:00:00Z",
      models: [model({ gatewayAlias, loadOptions })],
    };
  }

  it("finds the endpoint and model behind a Studio alias", () => {
    const endpoint = endpointWith("sh-1a2b3c4d-qwen-qwen3.8-27b", {
      nativeContextLength: 262144,
      contextLength: 40553,
      parallelSlots: 4,
      ggufVariant: "UD-IQ1_M",
      speculativeDecoding: true,
      serverBuild: "b10840-58670d128",
    });

    const found = findStudioLoadModel([endpoint], "sh-1a2b3c4d-qwen-qwen3.8-27b");

    expect(found?.endpointId).toBe(endpoint.id);
    expect(found?.model.gatewayAlias).toBe("sh-1a2b3c4d-qwen-qwen3.8-27b");
  });

  it("returns undefined for a non-Studio alias (loadOptions null)", () => {
    const endpoint = endpointWith("sh-1a2b3c4d-gemma", null);
    expect(findStudioLoadModel([endpoint], "sh-1a2b3c4d-gemma")).toBeUndefined();
  });

  it("returns undefined when nothing matches the alias", () => {
    expect(findStudioLoadModel([], "sh-nope")).toBeUndefined();
    expect(findStudioLoadModel([endpointWith("sh-a", null)], undefined)).toBeUndefined();
  });
});

describe("selfHostedSourceLabel", () => {
  const endpoint = (overrides: Partial<ModelEndpoint> = {}): ModelEndpoint => ({
    id: "1a2b3c4d-0000-4000-8000-000000000001",
    label: "studio box",
    access: "relay",
    serverKind: "unsloth_studio",
    hasUpstreamKey: true,
    anthropicDialect: true,
    status: "connected",
    createdAt: "2026-09-02T10:00:00Z",
    models: [model()],
    ...overrides,
  });

  it("names the server kind and endpoint behind a run-surface alias", () => {
    expect(selfHostedSourceLabel([endpoint()], "sh-1a2b3c4d-qwen-qwen3.8-27b")).toBe(
      "Unsloth Studio · studio box",
    );
  });

  it("falls back to Self-hosted for an unknown alias, an unresolved list, or an unprobed kind", () => {
    expect(selfHostedSourceLabel([endpoint()], "sh-ffffffff-other")).toBe("Self-hosted");
    expect(selfHostedSourceLabel(undefined, "sh-1a2b3c4d-qwen-qwen3.8-27b")).toBe("Self-hosted");
    expect(selfHostedSourceLabel([endpoint()], undefined)).toBe("Self-hosted");
    expect(
      selfHostedSourceLabel([endpoint({ serverKind: undefined })], "sh-1a2b3c4d-qwen-qwen3.8-27b"),
    ).toBe("Self-hosted · studio box");
  });
});

describe("displayModelName", () => {
  // Written by `self_hosted_canonical_model` (ge_cli_core.models.model_shapes).
  const NEMOTRON = "NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF";

  it("drops the self-hosted prefix and its provider segment", () => {
    expect(displayModelName(`self-hosted/unsloth/${NEMOTRON}`)).toBe(NEMOTRON);
    expect(displayModelName("self-hosted/lmstudio-community/qwen3.8-27b")).toBe(
      "qwen3.8-27b",
    );
  });

  it("drops the route a harness's provider adds in front of the self-hosted name", () => {
    // Codex runs carry `openai/self-hosted/<id>`; claude-code runs carry `self-hosted/<id>`.
    expect(displayModelName(`openai/self-hosted/unsloth/${NEMOTRON}`)).toBe(NEMOTRON);
    // Another provider's own `self-hosted/...` id is that provider's model, not ours.
    expect(displayModelName("openrouter/self-hosted/foo")).toBe("self-hosted/foo");
  });

  it("hides the OpenAI BYOK route prefix and the provider behind it", () => {
    expect(
      displayModelName("openai/byok/anthropic/claude-haiku-5-5"),
    ).toBe("claude-haiku-5-5");
  });

  it("shows an own-key run's model without the gateway route or its provider", () => {
    expect(displayModelName("openai/gradiated/z-ai/glm-5.3-flash")).toBe("z-ai/glm-5.3-flash");
    expect(displayModelName("openai/openrouter/anthropic/claude-x")).toBe("anthropic/claude-x");
    expect(displayModelName("openai/gpt-6-astra")).toBe("gpt-6-astra");
  });

  it("keeps a single-segment name whole", () => {
    expect(displayModelName("self-hosted/gpt-oss:20b")).toBe("gpt-oss:20b");
  });

  it("shows only the model, however deep the server's own id is", () => {
    // The slug is the server's model id (a Hugging Face repo such as unsloth/<model>), so it may nest.
    expect(displayModelName(`self-hosted/models/unsloth/${NEMOTRON}`)).toBe(NEMOTRON);
  });

  it("drops only a known provider, leaving the model's own namespace", () => {
    expect(displayModelName("openrouter/anthropic/claude-x")).toBe("anthropic/claude-x");
    expect(displayModelName("anthropic/claude-x")).toBe("claude-x");
    expect(displayModelName("linear/foo")).toBe("linear/foo");
    expect(displayModelName("openai/linear/foo")).toBe("linear/foo");
    for (const id of ["z-ai/glm-5.3", "sh-1a2b3c4d-qwen", "gpt-oss"]) {
      expect(displayModelName(id)).toBe(id);
    }
    expect(displayModelName(null)).toBeNull();
  });

  it("types a label as a plain string, never as the stored id's own type", () => {
    const stored = "self-hosted/unsloth/x" as const;
    expectTypeOf(displayModelName(stored)).toEqualTypeOf<string>();
    expectTypeOf(displayModelName(null)).toEqualTypeOf<null>();
  });

  it("strips only a self-hosted provider's configuration down to its last segment", () => {
    // OpenRouter admits a two-segment provider-relative name (platform_gateway_providers.py).
    expect(configurationModelLabel("openrouter", "self-hosted/foo")).toBe("self-hosted/foo");
  });

  it("labels a frozen configuration without repeating the provider", () => {
    expect(configurationModelLabel("self-hosted", `self-hosted/unsloth/${NEMOTRON}`)).toBe(NEMOTRON);
    // A self-hosted configuration whose name carries no prefix still shows the bare model.
    expect(configurationModelLabel("self-hosted", `unsloth/${NEMOTRON}`)).toBe(NEMOTRON);
    expect(configurationModelLabel("openrouter", "anthropic/claude-x")).toBe("anthropic/claude-x");
    expect(configurationModelLabel("gradiated", "z-ai/glm-5.3-flash")).toBe("z-ai/glm-5.3-flash");
  });
});
