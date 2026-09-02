/**
 * Self-hosted model servers on the run and settings surfaces (ticket 144).
 *
 * Display tables only. What is offered comes from the server: the roster's
 * `selfHostedModels` names the aliases a harness may run, and the endpoint
 * list carries the capability facts. Nothing here decides admission.
 */

import type {
  EndpointAccess,
  EndpointModel,
  EndpointStatus,
  KnownServerKind,
  ServerKind,
} from "@/contracts";

/** Mirrors `SELF_HOSTED_ALIAS_PATTERN` in `ge_core.models.model_shapes`. */
const SELF_HOSTED_ALIAS = /^sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$/;

export function isSelfHostedAlias(providerModelId: string): boolean {
  return SELF_HOSTED_ALIAS.test(providerModelId);
}

export const SERVER_KIND_LABEL: Record<KnownServerKind, string> = {
  lmstudio: "LM Studio",
  ollama: "Ollama",
  vllm: "vLLM",
  litellm: "LiteLLM",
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
  { kind: "vllm", port: 8000 },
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
};

export function statusPresentation(status: EndpointStatus): StatusPresentation {
  return STATUS[status] ?? STATUS.pending;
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
 * Capability chips for one model. A `null` capability is "the server did not
 * say", which renders as nothing rather than as "no": LM Studio reports
 * tool-use training, Ollama reports nothing, and a missing fact must not
 * read as a refusal.
 */
export function capabilityChips(model: EndpointModel): readonly CapabilityChip[] {
  const chips: CapabilityChip[] = [];
  if (model.supportsTools) chips.push({ label: "tools", tone: "model" });
  if (model.supportsVision) chips.push({ label: "vision", tone: "model" });
  if (model.supportsReasoning) chips.push({ label: "reasoning", tone: "model" });
  if (model.contextLength) {
    chips.push({ label: `${model.contextLength.toLocaleString()} ctx`, tone: "neutral" });
  }
  if (model.loaded === true) chips.push({ label: "loaded", tone: "ok" });
  if (model.loaded === false) chips.push({ label: "not loaded", tone: "warn" });
  return chips;
}

/** Copy the connector configuration; false when the browser refuses. */
export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}
