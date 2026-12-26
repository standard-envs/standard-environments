/**
 * Self-hosted model servers on the run and settings surfaces (ticket 144).
 * Display tables only; the server decides what is offered.
 */

import type {
  EndpointAccess,
  EndpointModel,
  EndpointStatus,
  KnownServerKind,
  ModelEndpoint,
  ServerKind,
} from "@/contracts";
import { KNOWN_CREDENTIAL_PROVIDERS } from "@/contracts";
import { isServiceProvider } from "@/lib/credential-catalog";

/** Mirrors `SELF_HOSTED_ALIAS_PATTERN` in `ge_cli_core.models.model_shapes`. */
const SELF_HOSTED_ALIAS = /^sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$/;

export function isSelfHostedAlias(providerModelId: string): boolean {
  return SELF_HOSTED_ALIAS.test(providerModelId);
}

/** Mirrors `SELF_HOSTED_MODEL_PREFIX` in `ge_cli_core.models.model_shapes` (the provider name). */
const SELF_HOSTED_PROVIDER = "self-hosted";
const SELF_HOSTED_MODEL_PREFIX = `${SELF_HOSTED_PROVIDER}/`;
/** The `openai/byok/` prefix of OWN_KEY_JUDGE_ROUTE_PATTERN in
 * ge_cli_core.models.model_shapes. */
const BYOK_MODEL_ROUTE = /^openai\/byok\//;

/** The last path segment of a self-hosted server's model id (`unsloth/<model>` → `<model>`). */
function bareModel(id: string): string {
  return id.split("/").filter(Boolean).at(-1) ?? id;
}

/** The gateway's OpenAI-compatible route (`harbor_model_name=f"openai/{...}"` in the API) that
 * codex and other OpenAI-protocol harnesses carry in front of a self-hosted name. */
const SELF_HOSTED_ROUTE = new RegExp(`^openai/(?=${SELF_HOSTED_MODEL_PREFIX})`);

const PROVIDERS: ReadonlySet<string> = new Set(
  KNOWN_CREDENTIAL_PROVIDERS.filter((provider) => !isServiceProvider(provider)),
);

/** The model id after a leading provider; `openai/` may also be the gateway route in
 * front of another provider (`openai/gradiated/z-ai/glm-5.3` is `z-ai/glm-5.3`). */
function withoutProvider(name: string): string {
  const [provider, ...rest] = name.split("/");
  if (rest.length === 0 || !PROVIDERS.has(provider)) return name;
  const model = rest.join("/");
  return provider === "openai" ? withoutProvider(model) : model;
}

/** A run's model name for display: the model alone, without its route or provider.
 * Display only, never a key. */
export function displayModelName<T>(name: T): T extends string ? string : T {
  type Label = T extends string ? string : T;
  // Review (PR 1127): a routed name shows bare like an unrouted one; bare self-hosted names are
  // the 2026-10-14 display choice, and stored values and leaderboard keys keep the full name.
  if (typeof name !== "string") return name as Label;
  const unrouted = name.replace(BYOK_MODEL_ROUTE, "").replace(SELF_HOSTED_ROUTE, "");
  if (!unrouted.startsWith(SELF_HOSTED_MODEL_PREFIX)) return withoutProvider(unrouted) as Label;
  return bareModel(unrouted.slice(SELF_HOSTED_MODEL_PREFIX.length)) as Label;
}

/** A frozen configuration's model alone; a self-hosted one shows its server's last segment. */
export function configurationModelLabel(provider: string, name: string): string {
  return provider === SELF_HOSTED_PROVIDER ? bareModel(name) : name;
}

export const SERVER_KIND_LABEL: Record<KnownServerKind, string> = {
  lmstudio: "LM Studio",
  ollama: "Ollama",
  unsloth_studio: "Unsloth Studio",
  vllm: "vLLM",
  litellm: "LiteLLM",
  llamacpp: "llama.cpp",
  openai_compatible: "OpenAI-compatible",
};

export function serverKindLabel(kind: ServerKind | undefined): string {
  if (!kind) return "not probed yet";
  return Object.hasOwn(SERVER_KIND_LABEL, kind)
    ? SERVER_KIND_LABEL[kind as KnownServerKind]
    : kind;
}

export const ACCESS_LABEL: Record<EndpointAccess, string> = {
  relay: "relay",
  public_url: "public URL",
};

/** The ports the common servers listen on by default; the relay form offers
 *  them as presets and accepts any other port. */
export const LOCAL_PORT_PRESETS: readonly {
  kind: KnownServerKind;
  port: number;
}[] = [
  { kind: "lmstudio", port: 1234 },
  { kind: "ollama", port: 11434 },
  { kind: "unsloth_studio", port: 8888 },
  { kind: "vllm", port: 8000 },
  { kind: "llamacpp", port: 8080 },
  { kind: "litellm", port: 4000 },
];

export interface StatusPresentation {
  readonly label: string;
  readonly tone: "ok" | "warn" | "err" | "neutral";
}

const STATUS: Record<EndpointStatus, StatusPresentation> = {
  pending: { label: "waiting for connector", tone: "warn" },
  connected: { label: "connected", tone: "ok" },
  disconnected: { label: "disconnected", tone: "err" },
  revoked: { label: "revoked", tone: "neutral" },
  unknown: { label: "unknown", tone: "neutral" },
};

/** A status this build does not know reads as "unknown", never as one of the
 *  states it happens to resemble. */
export function statusPresentation(status: EndpointStatus): StatusPresentation {
  return STATUS[status] ?? STATUS.unknown;
}

/**
 * Mirrors `CatalogUnavailableReason` in `ge_core.ports.model_gateway`; an
 * unlisted reason renders under its own id rather than disappearing.
 */
export const PROBE_REASON_LABEL: Record<string, string> = {
  credential_unusable: "the stored server token was refused",
  harbor_unavailable: "the platform could not reach Harbor",
  provider_timeout: "the server did not answer in time",
  provider_rate_limited: "the server rate-limited the probe",
  provider_unavailable: "the server could not be reached",
  invalid_response: "the server answered in an unexpected shape",
  response_too_large: "the model list was too large to read",
  connector_replaced:
    "the connector was replaced during the probe; refresh again",
  cache_expired: "the recorded model list expired",
};

export function probeReasonLabel(reason: string, hasUpstreamKey = true): string {
  if (reason === "credential_unusable" && !hasUpstreamKey) {
    return "the server requires authentication; no server token is stored";
  }
  return PROBE_REASON_LABEL[reason] ?? reason;
}

/** "seen 3 min ago"-style note; null when the server never dialled in. */
export function lastSeenNote(
  lastSeenAt: string | undefined,
  now = Date.now(),
): string | null {
  if (!lastSeenAt) return null;
  const at = Date.parse(lastSeenAt);
  if (Number.isNaN(at)) return null;
  const seconds = Math.max(0, Math.floor((now - at) / 1000));
  if (seconds < 60) return "seen just now";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `seen ${minutes} min ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `seen ${hours} h ago`;
  return `seen ${Math.floor(hours / 24)} days ago`;
}

export interface CapabilityChip {
  readonly label: string;
  readonly tone: "ok" | "warn" | "neutral" | "model";
}

/**
 * Capability chips for one model. A `null` capability means "the server did
 * not say" and renders as nothing, never as "no".
 */
export function capabilityChips(model: EndpointModel): readonly CapabilityChip[] {
  const chips: CapabilityChip[] = [];
  if (model.modelFormat) {
    chips.push({ label: model.modelFormat.toUpperCase(), tone: "neutral" });
  }
  if (model.quantization) {
    chips.push({
      label:
        model.quantizationSource === "declared"
          ? `${model.quantization} (declared)`
          : model.quantization,
      tone: "model",
    });
  } else if (needsQuantization(model)) {
    chips.push({ label: "quantization required to run", tone: "warn" });
  }
  if (model.parameterCount) {
    chips.push({ label: `${formatCompact(model.parameterCount)} params`, tone: "neutral" });
  }
  if (model.sizeBytes) {
    chips.push({ label: formatBytes(model.sizeBytes), tone: "neutral" });
  }
  if (model.supportsTools) chips.push({ label: "tools", tone: "model" });
  if (model.supportsVision) chips.push({ label: "vision", tone: "model" });
  if (model.supportsReasoning) {
    const tiers = model.reasoningEfforts?.length
      ? `: ${model.reasoningEfforts.join(" · ")}`
      : "";
    chips.push({ label: `reasoning${tiers}`, tone: "model" });
  }
  if (model.contextLength) {
    chips.push({ label: `${model.contextLength.toLocaleString()} ctx`, tone: "neutral" });
  }
  if (model.trainingContextLength) {
    chips.push({
      label: `${model.trainingContextLength.toLocaleString()} train ctx`,
      tone: "neutral",
    });
  }
  if (model.parallelSlots) {
    chips.push({ label: `${model.parallelSlots} slots`, tone: "neutral" });
  }
  if (model.speculativeDecoding) {
    chips.push({ label: "speculative", tone: "model" });
  }
  if (model.serverBuild) {
    chips.push({ label: `llama.cpp ${model.serverBuild}`, tone: "neutral" });
  }
  if (model.loaded === true) chips.push({ label: "loaded", tone: "ok" });
  if (model.loaded === false) chips.push({ label: "not loaded", tone: "warn" });
  return chips;
}

/** Formats a probe or model id can name that are never GGUF builds (mirrors the API). */
const NON_GGUF_FORMATS = ["mlx", "safetensors"];

/** The probed format decides; the model id is only a hint when the format is unknown. */
export function isGgufModel(model: EndpointModel): boolean {
  const format = (model.modelFormat ?? "").toLowerCase();
  if (format === "gguf") return true;
  if (NON_GGUF_FORMATS.includes(format)) return false;
  const id = model.modelId.toLowerCase();
  if (id.includes("gguf")) return true;
  return false;
}

/** A model the platform will not run until its quantization is known: a GGUF build,
 *  or one whose server stated a build the platform rejects. */
export function needsQuantization(model: EndpointModel): boolean {
  return (
    !model.quantization && (isGgufModel(model) || model.quantizationUnrecognized === true)
  );
}

/** The endpoint and model behind a run-surface alias, when it is a Studio
 *  model (`loadOptions` non-null). The gateway alias is unique across every
 *  caller's endpoints, so this is the launcher's only lookup key. */
export function findStudioLoadModel(
  endpoints: readonly ModelEndpoint[],
  gatewayAlias: string | undefined,
): { endpointId: string; model: EndpointModel } | undefined {
  const found = findSelfHostedModel(endpoints, gatewayAlias);
  return found?.model.loadOptions ? found : undefined;
}

/** The endpoint and model behind a run-surface alias, on any server kind. */
export function findSelfHostedModel(
  endpoints: readonly ModelEndpoint[],
  gatewayAlias: string | undefined,
): { endpointId: string; model: EndpointModel } | undefined {
  if (!gatewayAlias) return undefined;
  for (const endpoint of endpoints) {
    const model = endpoint.models.find((m) => m.gatewayAlias === gatewayAlias);
    if (model) return { endpointId: endpoint.id, model };
  }
  return undefined;
}

export interface SelfHostedSource {
  /** Endpoint identity; labels are editable and need not be unique. */
  readonly key: string;
  readonly label: string;
}

/** The server behind a run-surface alias, for picker groups and route
 *  labels: "Unsloth Studio · <endpoint label>", or "Self-hosted" when unknown. */
export function selfHostedSource(
  endpoints: readonly ModelEndpoint[] | undefined,
  gatewayAlias: string | undefined,
): SelfHostedSource {
  const endpoint = gatewayAlias
    ? endpoints?.find((candidate) =>
        candidate.models.some((model) => model.gatewayAlias === gatewayAlias),
      )
    : undefined;
  if (!endpoint) return { key: "unknown", label: "Self-hosted" };
  const kind = endpoint.serverKind ? serverKindLabel(endpoint.serverKind) : "Self-hosted";
  return { key: `endpoint:${endpoint.id}`, label: `${kind} · ${endpoint.label}` };
}

export function selfHostedSourceLabel(
  endpoints: readonly ModelEndpoint[] | undefined,
  gatewayAlias: string | undefined,
): string {
  return selfHostedSource(endpoints, gatewayAlias).label;
}

function formatCompact(value: number): string {
  return new Intl.NumberFormat("en-US", {
    notation: "compact",
    maximumFractionDigits: 1,
  }).format(value);
}

function formatBytes(value: number): string {
  const gigabytes = value / 1_000_000_000;
  return `${gigabytes.toLocaleString("en-US", { maximumFractionDigits: 1 })} GB`;
}

/** Copy the connector configuration; false when the browser refuses, which
 *  the caller must show — the token is rendered once. */
export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}
