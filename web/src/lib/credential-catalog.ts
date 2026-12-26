/**
 * What a credential looks like, per provider and kind.
 *
 * Two separate questions live here, and keeping them apart is the point:
 *
 * 1. **Which provider/kind pairs should the form offer?** Derived from
 *    `GET /agents`, which advertises `credentialProvider` and
 *    `credentialKinds` for every native harness regardless of what the caller
 *    has stored (`services/agents.py:165`). So the offer list follows the
 *    server, and a provider added server-side and wired to a harness appears
 *    with no change here.
 * 2. **What does its secret look like?** A descriptor table, because nothing in
 *    the API says that `openai/oauth_subscription` is a JSON file while
 *    `openrouter/api_key` is one line of text. That is API gap 2 in the survey;
 *    until it closes, the knowledge has to live somewhere and this is the one
 *    place it does.
 *
 * A provider with no descriptor still works — it renders under its own name
 * with a generic paste field. Unknown must degrade, not disappear: a provider
 * the server accepts and the form hides is a credential nobody can enter.
 */

import type {
  AgentVerdict,
  Credential,
  CredentialHealth,
  CredentialKind,
  CredentialProvider,
  CredentialSource,
  KnownCredentialProvider,
} from "@/contracts";

/** How the secret is supplied. A whole file is not a thing you paste well. */
export type SecretEntry = "paste" | "file";

export interface SecretDescriptor {
  /** What the field label says to supply, not the word "secret". */
  readonly hint: string;
  readonly entry: SecretEntry;
  /** Accept filter for the file picker, when `entry` is `file`. */
  readonly accept?: string;
}

export interface ProviderDescriptor {
  readonly label: string;
  /** Two letters, not an icon font: it has to survive a font that never
   *  loaded and a theme that inverted underneath it. */
  readonly glyph: string;
  /** Known delivery class when server option metadata is absent or stale. */
  readonly delivery?: "compute" | "service" | "task";
  readonly secrets: Partial<Record<CredentialKind, SecretDescriptor>>;
}

const PASTE_FALLBACK: SecretDescriptor = {
  hint: "Paste the credential",
  entry: "paste",
};

export const PROVIDER_DESCRIPTORS: Record<
  KnownCredentialProvider,
  ProviderDescriptor
> = {
  anthropic: {
    label: "Anthropic",
    glyph: "AN",
    secrets: {
      oauth_subscription: {
        hint: "Token from `claude setup-token`",
        entry: "paste",
      },
      api_key: { hint: "sk-ant-…", entry: "paste" },
    },
  },
  openai: {
    label: "OpenAI",
    glyph: "OA",
    secrets: {
      // A whole file. The old form said so in the label and still made you
      // open the file and copy it out by hand.
      oauth_subscription: {
        hint: "Upload ~/.codex-platform/auth.json from a separate codex login",
        entry: "file",
        accept: "application/json,.json",
      },
      api_key: { hint: "sk-…", entry: "paste" },
      admin_key: { hint: "sk-admin-… (reads billing; never runs a model)", entry: "paste" },
    },
  },
  antigravity: {
    label: "Antigravity",
    glyph: "AG",
    secrets: {
      // The whole token file agy's login helper mints; there is no API-key
      // path in the CLI at all, so no api_key descriptor is offered.
      oauth_subscription: {
        hint: "Upload or paste ~/.gemini/antigravity-cli/antigravity-oauth-token",
        entry: "file",
        accept: "application/json,.json,*/*",
      },
    },
  },
  xai: {
    label: "xAI",
    glyph: "XA",
    secrets: {
      // The session `grok login` writes; the platform refreshes it from here on, so
      // sign the laptop in separately (HOME=<dir> grok login) rather than share it.
      oauth_subscription: {
        hint: "Upload ~/.grok/auth.json from a separate grok login",
        entry: "file",
        accept: "application/json,.json,*/*",
      },
    },
  },
  google: {
    label: "Google",
    glyph: "GO",
    secrets: {
      oauth_subscription: {
        hint: "Terms unverified — stored, not runnable",
        entry: "paste",
      },
      api_key: { hint: "AIza…", entry: "paste" },
    },
  },
  openrouter: {
    label: "OpenRouter",
    glyph: "OR",
    secrets: { api_key: { hint: "sk-or-v1-…", entry: "paste" } },
  },
  cheaperinference: {
    label: "CheaperInference",
    glyph: "CI",
    secrets: { api_key: { hint: "Paste your CheaperInference API key", entry: "paste" } },
  },
  deepseek: {
    label: "DeepSeek",
    glyph: "DS",
    secrets: { api_key: { hint: "sk-…", entry: "paste" } },
  },
  gradiated: {
    label: "Gradiated",
    glyph: "GR",
    secrets: { api_key: { hint: "grad_…", entry: "paste" } },
  },
  huggingface: {
    label: "Hugging Face",
    glyph: "HF",
    delivery: "compute",
    // A compute credential: it starts a run's machines on your own account.
    secrets: { api_key: { hint: "Access token (hf_…) that can start Jobs", entry: "paste" } },
  },
  linear: {
    label: "Linear",
    glyph: "LI",
    delivery: "service",
    // A service credential: authenticates Linear and never runs models or machines.
    secrets: { api_key: { hint: "Linear personal API key", entry: "paste" } },
  },
  cursor: {
    label: "Cursor",
    glyph: "CU",
    secrets: {
      oauth_subscription: {
        hint: "Upload ~/.cursor/auth.json from agent login",
        entry: "file",
        accept: "application/json,.json",
      },
      api_key: { hint: "Cursor dashboard API key", entry: "paste" },
    },
  },
  meta: {
    label: "Meta",
    glyph: "ME",
    secrets: {
      // The auth.json a Linux `muse login` writes; a macOS sign-in stays in the Keychain.
      oauth_subscription: {
        hint: "Upload ~/.config/muse/auth.json from a Linux muse login",
        entry: "file",
        accept: "application/json,.json",
      },
      api_key: { hint: "Meta dashboard API key", entry: "paste" },
    },
  },
};

export const KIND_LABEL: Record<CredentialKind, string> = {
  oauth_subscription: "OAuth subscription",
  api_key: "API key",
  api_proxy: "CLI API proxy",
  admin_key: "Admin key",
};

/** The four billing tiers a launch snapshot can report (430); a closed enum
 *  the API owns, not a CLI-keyed table. */
export const CREDENTIAL_SOURCE_LABEL: Record<CredentialSource, string> = {
  // Review finding shown invalid: the gateway's keys are the owner's own (#1581), so this badge is
  // accurate to every viewer, the owner included; sentences say "the owner's keys" instead.
  platform: "owner's key",
  byo_oauth: "subscription",
  byo_api_key: "API key",
  unknown: "unrecorded credential",
};

function isKnown(
  provider: CredentialProvider,
): provider is KnownCredentialProvider {
  // `in` walks the prototype chain, so a server provider named `toString` or
  // `constructor` reported as known and then threw on `.secrets[kind]` --
  // `Object.prototype.toString` has no `secrets`. Own properties only.
  return Object.hasOwn(PROVIDER_DESCRIPTORS, provider);
}

/** A provider's display name — its own id when we ship no descriptor. */
export function providerLabel(provider: CredentialProvider): string {
  return isKnown(provider) ? PROVIDER_DESCRIPTORS[provider].label : provider;
}

/** Two letters for the row glyph, derived from the id when unknown. */
export function providerGlyph(provider: CredentialProvider): string {
  if (isKnown(provider)) return PROVIDER_DESCRIPTORS[provider].glyph;
  return provider.slice(0, 2).toUpperCase() || "??";
}

/** How to ask for this pair's secret, defaulting to a plain paste field. */
export function secretDescriptor(
  provider: CredentialProvider,
  kind: CredentialKind,
): SecretDescriptor {
  if (kind === "api_proxy") return { entry: "paste", hint: "Proxy API key" };
  if (!isKnown(provider)) return PASTE_FALLBACK;
  return PROVIDER_DESCRIPTORS[provider].secrets[kind] ?? PASTE_FALLBACK;
}

export interface ProviderOption {
  readonly provider: CredentialProvider;
  readonly label: string;
  /** The kinds the server says satisfy some harness, in a stable order. */
  readonly kinds: readonly CredentialKind[];
  /** The server's delivery for this path; `compute` starts machines, never a run's env. */
  readonly delivery?: string;
  /** Host variables this token also fills when a task declares one. */
  readonly taskSecretEnv?: readonly string[];
}

const NON_MODEL_DELIVERIES = new Set(["compute", "service", "task"]);

/** The provider's delivery: known non-model descriptors outrank stale model options. */
export function providerDelivery(
  provider: CredentialProvider,
  options?: readonly ProviderOption[],
): string | undefined {
  const known = isKnown(provider) ? PROVIDER_DESCRIPTORS[provider].delivery : undefined;
  const fromOptions = options?.find((option) => option.provider === provider)?.delivery;
  if (known === "service") return "service";
  if (known !== undefined && (fromOptions === undefined || !NON_MODEL_DELIVERIES.has(fromOptions))) {
    return known;
  }
  return fromOptions;
}

/** Whether *provider* is an external service credential (never model or default). */
export function isServiceProvider(
  provider: CredentialProvider,
  options?: readonly ProviderOption[],
): boolean {
  return providerDelivery(provider, options) === "service";
}

/** Whether a saved credential can be picked for a model seat in TeamSeatPicker. */
export function isModelSeatCredential(
  credential: Pick<Credential, "provider" | "kind">,
  options?: readonly ProviderOption[],
): boolean {
  if (credential.kind === "admin_key") return false;
  const delivery = providerDelivery(credential.provider, options);
  return delivery === undefined || !NON_MODEL_DELIVERIES.has(delivery);
}

/** Apply deployment narrowing to the server-authored credential options. */
export function filterProviderOptions(
  options: readonly ProviderOption[],
  allowed: readonly CredentialProvider[] = [],
): readonly ProviderOption[] {
  return options.filter(
    (option) => allowed.length === 0 || allowed.includes(option.provider),
  );
}

const KIND_ORDER: readonly CredentialKind[] = [
  "oauth_subscription",
  "api_key",
  "api_proxy",
  "admin_key",
];

/**
 * The provider/kind pairs to offer, read off the agent roster.
 *
 * `allowed` is the deployment's own narrowing (the module's `providers`
 * config); empty means "whatever the server advertises". A roster entry with no
 * `credentialProvider` is a harness that needs no credential and contributes
 * nothing here.
 *
 * Returns `[]` when the roster is empty, and the caller renders that as the
 * honest "the server advertises none" rather than substituting a guess — a
 * hardcoded fallback list is exactly how a form ends up offering a provider the
 * server will refuse.
 */
export function providerOptionsFromRoster(
  roster: readonly AgentVerdict[],
  allowed: readonly CredentialProvider[] = [],
): readonly ProviderOption[] {
  const kindsByProvider = new Map<CredentialProvider, Set<CredentialKind>>();
  for (const agent of roster) {
    const provider = agent.credentialProvider;
    if (!provider) continue;
    if (allowed.length > 0 && !allowed.includes(provider)) continue;
    const kinds = kindsByProvider.get(provider) ?? new Set<CredentialKind>();
    for (const kind of agent.credentialKinds) kinds.add(kind);
    kindsByProvider.set(provider, kinds);
  }

  return [...kindsByProvider.entries()]
    .map(([provider, kinds]) => ({
      provider,
      label: providerLabel(provider),
      kinds: KIND_ORDER.filter((kind) => kinds.has(kind)),
    }))
    .filter((option) => option.kinds.length > 0)
    .sort((a, b) => a.label.localeCompare(b.label));
}

/* ── health ───────────────────────────────────────────────────────────── */

export interface HealthPresentation {
  readonly label: string;
  readonly tone: "ok" | "warn" | "err" | "neutral";
}

/**
 * How each health state reads on screen.
 *
 * `expiring_soon` and `unknown` are both runnable (`RUNNABLE_HEALTH`), so
 * neither is an error — but neither is silent either. That is the whole reason
 * the server returns six values instead of a boolean, and rendering them as one
 * would throw the distinction away at the last step.
 */
const HEALTH: Record<CredentialHealth, HealthPresentation> = {
  valid: { label: "valid", tone: "ok" },
  expiring_soon: { label: "expiring soon", tone: "warn" },
  expired: { label: "expired", tone: "err" },
  revoked: { label: "revoked", tone: "neutral" },
  unsupported: { label: "unsupported", tone: "err" },
  // Not merged into `valid`: no expiry recorded means we have not checked, not
  // that it is fine. Still runnable, so it is neutral rather than a warning.
  unknown: { label: "expiry unknown", tone: "neutral" },
};

export function healthPresentation(
  health: CredentialHealth,
): HealthPresentation {
  return HEALTH[health] ?? HEALTH.unknown;
}

/**
 * The expiry line, in whole days.
 *
 * Rounded down deliberately: a token with 23 hours left should read "expires
 * today", never "expires in 1 day". `expiring_soon` is computed server-side
 * against a threshold this client cannot see (survey API gap 3), so the day
 * count here informs the sentence and never decides the state — the chip is
 * always the server's word.
 */
export function expiryNote(
  expiresAt: string | undefined,
  now = Date.now(),
): string | null {
  if (!expiresAt) return null;
  const at = Date.parse(expiresAt);
  if (Number.isNaN(at)) return null;
  // Each side floors its own magnitude. `Math.floor` on a negative rounds away
  // from zero, so a single expression reported 25 hours ago as "2 days ago" --
  // an off-by-one that always over-states how stale a token is.
  if (at < now) {
    const elapsed = Math.floor((now - at) / 86_400_000);
    if (elapsed === 0) return "expired today";
    return `expired ${elapsed === 1 ? "yesterday" : `${elapsed} days ago`}`;
  }
  const days = Math.floor((at - now) / 86_400_000);
  if (days === 0) return "expires today";
  return `expires in ${days === 1 ? "1 day" : `${days} days`}`;
}
