import { screen } from "@testing-library/react";

import type { AgentRosterEntry, Credential, RunTargetSelection } from "@/contracts";
import { modelsFrom, verdictOf } from "@/data/roster.test-support";
import { cardRowKey } from "@/lib/harness-versions";

export const CREDENTIAL_ID = "d13b3791-bba3-4ba8-a328-ad21f0696510";
export const OTHER_CREDENTIAL_ID = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";

/** Options from `rows`, and each card's full row as the picker reads it: a card
 *  on a picked release holds that release's own row. */
export function selectorRoster(
  rows: readonly AgentRosterEntry[],
  cards: readonly RunTargetSelection[] = [],
) {
  const held = new Map(rows.map((row) => [row.name, row]));
  for (const card of cards) {
    const row = rows.find((candidate) => candidate.name === card.harness);
    if (row && card.harnessVersion) {
      held.set(cardRowKey(card), { ...row, listedVersion: card.harnessVersion });
    }
  }
  return { agents: rows.map(verdictOf), rows: held, onLoadAgentModels: modelsFrom(rows) };
}

/** One OpenRouter catalog model as the roster sends it. */
export function model(
  providerModelId: string,
  options: {
    free?: boolean;
    available?: boolean;
    reason?: "cache_expired" | "provider_unavailable";
  } = {},
) {
  return {
    providerModelId,
    harborModelName: `openrouter/${providerModelId}`,
    provider: "openrouter",
    displayName: `Display ${providerModelId}`,
    contextLength: 131_072,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: ["tools"],
    price: {
      inputUsdPerToken: options.free ? "0" : "0.00000125",
      outputUsdPerToken: options.free ? "0" : "0.00001",
      requestUsd: null,
      imageUsd: null,
      webSearchUsd: null,
      internalReasoningUsd: null,
      inputCacheReadUsdPerToken: null,
      inputCacheWriteUsdPerToken: null,
      currency: "USD" as const,
      tokenUnit: "token" as const,
      requestUnit: "request" as const,
      imageUnit: "image" as const,
      observedAt: "2026-08-24T12:00:00Z",
    },
    efforts: [],
    isFree: options.free ?? false,
    available: options.available ?? true,
    ...(options.reason ? { availabilityReason: options.reason } : {}),
  };
}

/** A harness on an OpenRouter key whose fresh list holds `models`. */
export function openRouterAgent(
  name: string,
  models = [model("vendor/free", { free: true }), model("vendor/paid")],
  credentialId = CREDENTIAL_ID,
): AgentRosterEntry {
  return {
    name,
    state: "available",
    credentialProvider: "openrouter",
    credentialKinds: ["api_key"],
    satisfyingCredentialId: credentialId,
    satisfyingCredentialSource: "byo_api_key",
    routing: {
      classification: "shared-routing",
      acceptedProviders: ["openrouter"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      sourceSha256: "fixture-proof",
      evidenceFreshness: "fresh",
    },
    modelCatalog: {
      state: "credential_derived",
      choices: models
        .filter((item) => item.available)
        .map((item) => item.providerModelId),
      freshness: "fresh",
      models,
      observedAt: "2026-08-24T12:00:00Z",
      freshUntil: "2026-08-24T12:05:00Z",
      staleUntil: "2026-08-24T12:30:00Z",
      providerTotal: models.length,
      truncated: false,
    },
  };
}

/** Claude Code on an Anthropic sign-in, with two vault sign-ins to choose between. */
export function nativeRouteFixtures() {
  const claude: AgentRosterEntry = {
    name: "claude-code",
    state: "available",
    credentialProvider: "anthropic",
    credentialKinds: ["oauth_subscription", "api_key"],
    satisfyingCredentialId: CREDENTIAL_ID,
    satisfyingCredentialSource: "byo_oauth",
    routing: {
      classification: "subscription-cli",
      routingMechanism: "external_cli",
      acceptedProviders: ["anthropic"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      sourceSha256: "claude-proof",
      gatewaySmokeProven: true,
      gatewaySmokeModel: "openrouter/anthropic/claude-sonnet-5",
      evidenceFreshness: "fresh",
    },
    modelCatalog: {
      state: "credential_derived",
      choices: ["claude-sonnet-5", "claude-opus-5"],
    },
  };
  /** Shape of `GET /credentials` rows after `credentialFromWire` (client.ts). */
  function credential(
    id: string,
    label: string,
    overrides: Partial<Credential> = {},
  ): Credential {
    return {
      id,
      provider: "anthropic",
      kind: "oauth_subscription",
      label,
      fingerprint: `fp-${id.slice(0, 8)}`,
      hint: "sk-ant-…4wAA",
      credentialSource: "byo_oauth",
      health: "valid",
      usable: true,
      isDefault: false,
      createdAt: "2026-09-11T16:25:35Z",
      ...overrides,
    };
  }
  const target: RunTargetSelection = {
    harness: claude.name,
    providerModelId: "claude-sonnet-5",
    credentialId: CREDENTIAL_ID,
    credentialSource: "byo_oauth",
  };
  const two = [
    credential(CREDENTIAL_ID, "Anthropic 2", { isDefault: true }),
    credential(OTHER_CREDENTIAL_ID, "Main"),
  ];
  /** The claude-code card's route select. */
  const route = () =>
    screen.getByRole("combobox", { name: "claude-code route" });
  return { claude, credential, target, two, route };
}
