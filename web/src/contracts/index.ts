/**
 * Domain vocabulary — Harbor's names, not parallel ones (SPEC D11).
 *
 * This package is deliberately dependency-free and side-effect-free: it is
 * the ONE thing both `src/data` (the API seam) and `src/modules` (the UI
 * modules) are allowed to share. Modules may import types from here; they
 * may never import the data layer itself. See src/modules/README.md.
 */

/** Recorded gateway spend on the opening key and priced call counts. */
export interface GatewayCostSummary {
  readonly cost_usd: number | null;
  readonly cost_usd_known: number;
  readonly call_count: number;
}

/** Retained agent usage with separate recorded cost, estimates and coverage. */
export interface RetainedMetrics {
  readonly total_trajectories: number;
  readonly observed_trajectories: number;
  readonly missing_trajectory_inventory?: boolean;
  readonly known_prompt_tokens: number | null;
  readonly prompt_tokens_covered_trajectories: number;
  readonly known_cached_tokens: number | null;
  readonly cached_tokens_covered_trajectories: number;
  readonly known_completion_tokens: number | null;
  readonly completion_tokens_covered_trajectories: number;
  readonly known_cost_usd: number | null;
  readonly cost_usd_covered_trajectories: number;
  readonly recorded_cost_scope?: "job" | null;
  readonly estimated_cost_usd: number | null;
  readonly estimated_trajectories: number;
  readonly pricing_basis: string | null;
}

/* ── Identity (SPEC §6.2, D2) ─────────────────────────────────────────── */

/** `dev` is a friend the owner promoted: admin reach, not the owner (`admin`). */
export const ROLES = ["contributor", "lab", "dev", "admin"] as const;
export type Role = (typeof ROLES)[number];

export interface Identity {
  /** Opaque internal id. Provider subjects live elsewhere, per SPEC D2. */
  readonly userId: string;
  readonly displayName: string;
  readonly role: Role;
  /** Reviewing is a capability, not a role (SPEC §6.2). */
  readonly canReview: boolean;
  /** The sign-in email the verified session carries; absent for a local fixture. */
  readonly email?: string | null;
}

/* ── Credentials (SPEC §5.3c, §8.4j — the vault) ──────────────────────── */

/**
 * Providers we can reason about. Deliberately not "everything Harbor's agent
 * roster can reach": a member here is a claim that we know which env vars
 * satisfy it and what its terms permit. Ticket 102 keeps the rest visible but
 * unavailable rather than inventing an `unknown` credential provider.
 */
/** The providers this client ships descriptors for. */
export const KNOWN_CREDENTIAL_PROVIDERS = [
  "anthropic",
  "openai",
  "google",
  "openrouter",
  "antigravity",
  "xai",
  "cheaperinference",
  "deepseek",
  "gradiated",
  "huggingface",
  "cursor",
  "meta",
] as const;

/** One of `KNOWN_CREDENTIAL_PROVIDERS`, so the list is written once. */
export type KnownCredentialProvider = (typeof KNOWN_CREDENTIAL_PROVIDERS)[number];

/**
 * Any provider the server names, known to this client or not.
 *
 * `CredentialProvider` on the server is a `StrEnum` that grows — antigravity is
 * the next one. Parsing it as a closed union here meant a provider added
 * server-side would fail validation inside the *agent roster* and break that
 * whole page rather than show up. The known union survives for autocomplete and
 * for the descriptor table; the wire accepts whatever arrives.
 */
export type CredentialProvider = KnownCredentialProvider | (string & {});

/** OAuth is the primary path, not the fallback (R24) — it is materially
 *  cheaper than API billing for Gemini, Claude, and Codex. R27 has users
 *  supplying both, so this is per-credential rather than per-user. */
export type CredentialKind = "oauth_subscription" | "api_key" | "api_proxy" | "admin_key";

/** One server-authored credential path offered by this deployment. */
export interface CredentialOption {
  readonly provider: CredentialProvider;
  readonly label: string;
  readonly kinds: readonly CredentialKind[];
  readonly delivery: string;
  /** Host variables a task may read this credential as; absent means none. */
  readonly taskSecretEnv?: readonly string[];
}

/** REST computes display health on read. Zero reads the stored projection.
 * Use `usable` for launch eligibility, which can include `expiring_soon` and `unknown`. */
export type CredentialHealth =
  | "valid"
  | "expiring_soon"
  | "expired"
  | "revoked"
  | "unsupported"
  | "unknown";

/**
 * Whose credential paid for a run's model spend.
 *
 * What this actually gates, as built: `submission_eligibility.py` requires
 * gate evidence whose credential provenance was *recorded* for a submission
 * targeting `rfq` or `catalog`, and exempts `review_only`. Every recorded
 * tier qualifies — `platform`, `byo_oauth`, and `byo_api_key` alike. Only
 * `unknown` is refused, because a run nobody attributed has no receipt chain.
 *
 * Until 2026-08-26 this required `platform` specifically. The principal
 * overturned that: running against your own credential is the product, so
 * eligibility turns on the receipt (`host_attested`), never on whose key paid
 * — which is what the benchmark path already did.
 */
export type CredentialSource =
  | "platform"
  | "byo_oauth"
  | "byo_api_key"
  | "unknown";

/**
 * A stored credential, as the server is willing to describe it.
 *
 * **There is deliberately no `secret` field, and that is the contract, not an
 * omission.** The server has no endpoint that would populate one — a
 * credential that can render into a page is a credential that ends up in a
 * screenshot. `hint` is the few characters safe to show and `fingerprint` is a
 * salted digest: enough to tell two keys apart, not enough to use one.
 */
export interface Credential {
  readonly id: string;
  readonly provider: CredentialProvider;
  readonly kind: CredentialKind;
  readonly proxyUrl?: string;
  readonly tailnetId?: string;
  /** The user's own name for it. Two keys from one provider are otherwise
   *  indistinguishable in a list. */
  readonly label: string;
  /** Salted digest on the REST metadata response only. */
  readonly fingerprint?: string;
  /** `sk-ant-…4f2a`, or `auth.json` for a blob with no useful prefix. */
  readonly hint: string;
  readonly credentialSource: CredentialSource;
  /** The server's six-state display answer. Separate from
   *  `usable` because `expiring_soon` is runnable *and* worth saying. */
  readonly health: CredentialHealth;
  /** False when revoked, expired, or of a provider/kind pair with no verified
   *  mapping. Rendered disabled-with-a-reason rather than hidden: "why can I
   *  not run this?" has to be answerable (SPEC §8.4a). */
  readonly usable: boolean;
  /** The owner's one default for this provider, whatever its kind. */
  readonly isDefault: boolean;
  readonly unusableReason?: string;
  /** The launcher's pre-filled cap when this subscription is the judge (442);
   *  set only for `oauth_subscription`, from the same registry row as the roster. */
  readonly defaultMaxConcurrency?: number;
  /** Variables that reach this saved key through the gateway with an SE key, the key
   *  shown as a placeholder; absent when the gateway cannot serve this row. */
  readonly gatewayEnv?: Readonly<Record<string, string>>;
  /** True when a CLI lists models with this sign-in's provider and kind, so
   *  Settings offers Refresh models on it. */
  readonly listsModels?: boolean;
  /** The admin key this API key reads its spend through, when one is assigned. */
  readonly adminCredentialId?: string;
  /** An admin key's balance its owner entered, which Check usage estimates from. */
  readonly statedBalance?: CredentialStatedBalance;
  readonly createdAt: string;
  readonly lastUsedAt?: string;
  readonly expiresAt?: string;
  readonly revokedAt?: string;
}

/** One CLI release that Refresh models queued a listing for (API `CliListingRead`). */
export interface CliListing {
  readonly harness: string;
  readonly version: string;
}

/** A balance copied from the provider's billing page (USD), and the day read. */
export interface CredentialStatedBalance {
  readonly amount: string;
  /** The day it was read, as YYYY-MM-DD. */
  readonly on: string;
}

/** One plan window from a usage check. `usedPercent` is consumed. */
export interface CredentialUsageWindow {
  readonly label: string;
  readonly usedPercent: number;
  readonly remainingPercent: number;
  readonly resetsAt?: string;
}

/** Money still available on a credential, as a decimal string. */
export interface CredentialUsageBalance {
  readonly amount: string;
  readonly currency: string;
  readonly label: string;
}

/**
 * Allowance from one Check usage click. There is no secret field.
 * The server stores the last click and the page reads it until the next one.
 */
export interface CredentialUsage {
  readonly credentialId: string;
  readonly status: "ok" | "unavailable" | "unsupported";
  readonly detail: string;
  readonly windows: readonly CredentialUsageWindow[];
  readonly balance?: CredentialUsageBalance;
  readonly spent?: CredentialUsageBalance;
  readonly checkedAt: string;
}

/** The owner can share a network among their own provider logins. */
export interface SavedTailnet {
  readonly tailnet_id: string;
  readonly label: string;
  /** When the key was saved; absent or null where no day was kept. */
  readonly saved_at?: string | null;
}

export type TailnetChange =
  | { id?: string; label: string; secret: string }
  | { remove: string };

/** What the add form sends. `secret` exists here and in no read model. */
export interface CredentialDraft {
  readonly provider: CredentialProvider;
  readonly kind: CredentialKind;
  readonly proxyUrl?: string;
  readonly tailnetId?: string;
  /** Left out, the server names it after the provider. */
  readonly label?: string;
  readonly secret: string;
  /** An API key's admin key, read for its spend; left out, none is assigned. */
  readonly adminCredentialId?: string;
  /** An admin key's entered balance; left out, none is set. */
  readonly statedBalance?: CredentialStatedBalance;
}

/** What the edit form sends. A field left out is kept; a `secret` replaces
 *  the stored one in place, and provider and kind never change. */
export interface CredentialPatch {
  readonly proxyUrl?: string;
  readonly tailnetId?: string | null;
  readonly label?: string;
  readonly secret?: string;
  /** A new admin key for an API key; `null` removes the assignment. */
  readonly adminCredentialId?: string | null;
  /** A new entered balance for an admin key; `null` removes it. */
  readonly statedBalance?: CredentialStatedBalance | null;
}

/**
 * The artifact-scrubber floor (SPEC §8.4j), restated client-side so a paste
 * that will be refused is refused before it travels.
 *
 * Not a duplicated *rule* — the server refuses independently and is the
 * authority. This is the same number in the place that can say so without a
 * round trip, and the message says why, because "invalid credential" makes a
 * contributor retype the same thing.
 */
export const MIN_CREDENTIAL_LENGTH = 8;

/** `UserCredentialCreate`/`UserCredentialUpdate` cap a label at 120 characters. */
export const MAX_CREDENTIAL_LABEL_LENGTH = 120;
/** A saved key's name is the `/k/<name>` part of the gateway URL (`saved_key_routes.py`). */
export const CREDENTIAL_NAME_PATTERN = /^[a-z0-9_]+$/;
export const CREDENTIAL_NAME_RULE = "Names use lowercase letters, numbers and underscores.";

/* ── Self-hosted model servers (ticket 144, ADR-0006) ─────────────────── */

/** How the platform reaches the server: through its own relay (the user runs
 *  a downloaded connector) or by fetching a public HTTPS URL the user pasted. */
export type EndpointAccess = "relay" | "public_url";

/** The server kinds the probe can tell apart; the wire stays open like
 *  `CredentialProvider` so a kind added server-side renders under its id. */
export type KnownServerKind =
  | "lmstudio"
  | "ollama"
  | "unsloth_studio"
  | "vllm"
  | "litellm"
  | "llamacpp"
  | "openai_compatible";
export type ServerKind = KnownServerKind | (string & {});

/** `unknown` is the client's own degradation for a status added server-side,
 *  so one new state cannot fail the whole list. */
export type EndpointStatus =
  | "pending"
  | "connected"
  | "disconnected"
  | "revoked"
  | "unknown";

/** One model the server reported, with the gateway alias that names it on
 *  the run surface. Capability tri-state: `null` is "the server did not say". */
export interface EndpointModel {
  readonly modelId: string;
  readonly displayName: string;
  /** Slash-free `sh-<endpoint>-<slug>`; the run surface's provider model id. */
  readonly gatewayAlias: string;
  readonly harborModelName: string;
  readonly supportsTools: boolean | null;
  readonly supportsVision: boolean | null;
  readonly supportsReasoning: boolean | null;
  /** Effort tiers the server stated; `null` when it never said. */
  readonly reasoningEfforts?: readonly string[] | null;
  readonly defaultReasoningEffort?: string | null;
  readonly contextLength: number | null;
  readonly loaded: boolean | null;
  readonly modelFormat: string | null;
  /** The build runs pin to: probed when the server said, else declared. */
  readonly quantization: string | null;
  readonly declaredQuantization: string | null;
  readonly quantizationSource: "probed" | "declared" | null;
  /** The server stated a build the platform rejects; the owner declares the real one. */
  readonly quantizationUnrecognized?: boolean;
  readonly trainingContextLength: number | null;
  readonly parameterCount: number | null;
  readonly sizeBytes: number | null;
  readonly parallelSlots: number | null;
  readonly speculativeDecoding: boolean | null;
  readonly serverBuild: string | null;
  /** Only a certified model is offered as a judge (per-model probe). */
  readonly judgeCertified: boolean;
  readonly judgeCertifiedAt?: string;
  readonly judgeCertificationReason?: string;
  readonly seenAt: string;
  /** Prefill for the Studio load form; null off every other server kind. */
  readonly loadOptions: StudioLoadOptions | null;
  /** What a run on this model uses: the owner's values and its reasoning literal. */
  readonly sampling?: SamplingValues | null;
  /** The fields `sampling` may carry, as the API's registry states them. */
  readonly samplingFields?: readonly SamplingField[];
}

/** Set sampling values by field name; an absent field uses the server default. */
export type SamplingValues = Readonly<Record<string, number | string>>;

/** One sampling field a model's owner may set, with its accepted range. */
export interface SamplingField {
  readonly name: string;
  readonly label: string;
  readonly description: string;
  readonly kind: "float" | "int" | "choice";
  readonly minimum: number;
  readonly maximum: number | null;
  /** The lower bound itself is refused. */
  readonly exclusiveMinimum: boolean;
  /** Gateway protocols whose requests carry the field to the server. */
  readonly protocols: readonly string[];
  /** A choice field's values for this model; one value cannot be changed. */
  readonly choices?: readonly string[];
}

/** What the launcher and settings card prefill from; null off a non-Studio
 *  endpoint (SPEC studio-load layer 1). */
export interface StudioLoadOptions {
  readonly requested?: StudioLoadRequest | null;
  readonly nativeContextLength: number | null;
  readonly contextLength: number | null;
  readonly parallelSlots: number | null;
  readonly ggufVariant: string | null;
  readonly speculativeDecoding: boolean | null;
  readonly serverBuild: string | null;
  /** What the model's last load reported, by the API's load-setting names. */
  readonly settings?: Readonly<Record<string, string | readonly string[]>>;
}

/** ``POST .../models/{gatewayAlias}/load`` body. Lanes and context length are
 *  a user specification — never defaulted by the client. */
export interface StudioLoadRequest {
  readonly contextLength: number;
  readonly lanes: number;
  readonly ggufVariant: string | null;
  readonly cacheTypeKv: string | null;
  readonly speculativeType: string | null;
  readonly gpuMemoryMode: string | null;
  readonly llamaExtraArgs: readonly string[];
}

export type StudioLoadState = "loading" | "loaded" | "failed" | "idle";

/** Load/unload progress, combining the process-local job and the live poll. */
export interface StudioLoadStatus {
  readonly state: StudioLoadState;
  readonly phase: string | null;
  readonly fraction: number | null;
  readonly bytesLoaded: number | null;
  readonly bytesTotal: number | null;
  readonly error: string | null;
  readonly startedAt: string | null;
}

/**
 * A registered server. No secret field: tokens and upstream keys live behind
 * references and are never readable back.
 */
export interface ModelEndpoint {
  readonly id: string;
  readonly label: string;
  readonly access: EndpointAccess;
  readonly serverKind?: ServerKind;
  readonly publicUrl?: string;
  readonly relayPort?: number;
  readonly hasUpstreamKey: boolean;
  /** The server answered `/v1/messages`, so Anthropic-dialect harnesses can
   *  reach it directly through the gateway too. */
  readonly anthropicDialect: boolean;
  readonly status: EndpointStatus;
  readonly createdAt: string;
  readonly lastSeenAt?: string;
  readonly lastProbeAt?: string;
  readonly revokedAt?: string;
  /** Why the last probe failed, when the response carried one. */
  readonly probeReason?: string;
  readonly models: readonly EndpointModel[];
}

export interface ConnectorDownload {
  readonly platform: string;
  readonly url: string;
  readonly sha256: string;
  readonly binary: string;
}

/** Returned exactly once, from the create call: the rendered connector
 *  config carries the endpoint's token and is not readable again. */
export interface EndpointConnector {
  readonly frpcToml: string;
  /** The relay CA the connector pins; saved next to `frpc.toml`. */
  readonly caPem: string;
  readonly caFileName: string;
  readonly runCommands: Readonly<Record<string, string>>;
  readonly relayHost: string;
  readonly relayPort: number;
  readonly assignedPort: number;
  readonly frpVersion: string;
  readonly downloads: readonly ConnectorDownload[];
}

export interface EndpointCreated {
  readonly endpoint: ModelEndpoint;
  readonly connector?: EndpointConnector;
}

/** What the add form sends. `upstreamApiKey` exists here and in no read model. */
export interface EndpointDraft {
  readonly label?: string;
  readonly access: EndpointAccess;
  /** Relay mode: the port the server listens on at the user's machine. */
  readonly localPort?: number;
  /** Public mode: the HTTPS origin the platform will fetch. */
  readonly publicUrl?: string;
  readonly upstreamApiKey?: string;
}

/** What the edit form sends. A field left out is kept; `upstreamApiKey: null`
 *  clears the stored token, and a string replaces it. */
export interface EndpointPatch {
  readonly label?: string;
  readonly publicUrl?: string;
  readonly upstreamApiKey?: string | null;
}

/* ── Native Harbor agents (ticket 102) ────────────────────────────────── */

export type CatalogFreshness = "fresh" | "stale" | "unavailable";

export type CatalogUnavailableReason =
  | "credential_unusable"
  | "harbor_unavailable"
  | "provider_timeout"
  | "provider_rate_limited"
  | "provider_unavailable"
  | "invalid_response"
  | "response_too_large"
  | "connector_replaced"
  | "cache_expired"
  | "platform_key_missing"
  | "platform_key_unusable"
  | "listing_unsupported"
  | "listing"
  | "listing_timed_out";

export interface AgentModelPrice {
  readonly inputUsdPerToken: string;
  readonly outputUsdPerToken: string;
  readonly requestUsd: string | null;
  readonly imageUsd: string | null;
  readonly webSearchUsd: string | null;
  readonly internalReasoningUsd: string | null;
  readonly inputCacheReadUsdPerToken: string | null;
  readonly inputCacheWriteUsdPerToken: string | null;
  readonly currency: "USD";
  readonly tokenUnit: "token";
  readonly requestUnit: "request";
  readonly imageUnit: "image";
  readonly observedAt: string;
}

export interface AgentCatalogModel {
  readonly providerModelId: string;
  readonly harborModelName: string;
  /** The accepted selection ID when the picker offers the Harbor name instead. */
  readonly gatewaySelectionId?: string;
  /** Catalog provider id ("openrouter", "cheaperinference") for gateway rows;
   *  absent for direct and self-hosted catalogs. Labels derive from it. */
  readonly provider?: string;
  readonly displayName: string;
  /* Null for subscription-CLI catalogs — the subscription pays, not the
     token (138.A). */
  readonly contextLength: number | null;
  /* Optional: wire catalog rows always carry it, but OpenRouter gateway rows
     (liveModelFromOption) and self-hosted rows list no selectable windows. */
  readonly contextWindows?: readonly number[];
  readonly inputModalities: readonly string[];
  readonly outputModalities: readonly string[];
  readonly supportedParameters: readonly string[];
  readonly price: AgentModelPrice | null;
  readonly efforts: readonly string[];
  readonly defaultEffort?: string;
  readonly isFree: boolean;
  readonly available: boolean;
  readonly availabilityReason?: CatalogUnavailableReason;
}

export interface AgentModelCatalog {
  /** `credential_derived` choices belong only to the unique runnable
   * credential selected by the server for this agent. */
  readonly state:
    | "runtime_default"
    | "credential_derived"
    | "gateway_proven"
    | "unknown";
  /** Legacy string choices remain for non-live provider paths. */
  readonly choices: readonly string[];
  readonly freshness?: CatalogFreshness;
  readonly reason?: CatalogUnavailableReason;
  readonly models?: readonly AgentCatalogModel[];
  readonly observedAt?: string;
  readonly freshUntil?: string;
  readonly staleUntil?: string;
  readonly providerTotal?: number;
  readonly truncated?: boolean;
  /** A sign-in's list the main VM stored; Settings' refresh re-lists it. */
  readonly userListed?: boolean;
  /** The CLI release that stored list was taken at, which may predate the pick. */
  readonly listedRelease?: string;
}

/** A launch option value as Harbor's flag kinds take it (str, int, bool, enum). */
export type LaunchOptionValue = string | number | boolean;
export type LaunchOptions = Readonly<Record<string, LaunchOptionValue>>;

/** One user-facing agent tunable, as the pinned Harbor agent declares it and
 *  the roster publishes it (launch-options layer 2). */
export interface LaunchOption {
  readonly name: string;
  readonly kind: "str" | "int" | "bool" | "enum";
  readonly choices: readonly string[];
  readonly default?: LaunchOptionValue;
  readonly source: "cli_flag" | "env_var" | "agent_option";
  /** Set when the choices come from the picked catalog model (`efforts`). */
  readonly catalogField?: string;
  /** A tiered model runs only with a value (agy's base takes `--effort`). */
  readonly required?: boolean;
  /** What leaving it unset says, where that is not the model's or the CLI's default. */
  readonly unset?: string;
  readonly gatewayProviders?: readonly string[];
}

/** One ordered browser intent. Credential fields are metadata identity only. */
export interface RunTargetSelection {
  readonly harness: string;
  readonly providerModelId?: string;
  readonly gateway?: "litellm";
  readonly credentialId?: string;
  readonly credentialSource?: CredentialSource;
  /** Launch options for the selected route, keyed by Harbor kwarg; absent means
   *  the agent's defaults. Offered from the roster's `launchOptions`. */
  readonly options?: LaunchOptions;
  /** The pick's own source freshness (PR 236, Greptile P1): lets launch
   *  validation trust a live-fresh pick over a stale embedded snapshot. */
  readonly modelFreshness?: CatalogFreshness;
  /** Selected gateway catalog row retained when live search exceeds the roster page. */
  readonly gatewayCatalogModel?: AgentCatalogModel;
  /** The picked harness CLI release; absent freezes the newest at launch. */
  readonly harnessVersion?: string;
  /** True switches compaction on for this card's agent alone; absent is off. */
  readonly compaction?: boolean;
  /** A join to a campaign locked at the CLI's default effort: it names no level. */
  readonly keepsDefaultEffort?: boolean;
}

/** The releases a harness card may pick, newest first (roster `harness_versions`). */
export interface HarnessVersions {
  readonly versions: readonly string[];
  readonly newestVersion: string | null;
  readonly syncedAt: string | null;
}

export interface HarnessRouting {
  readonly classification:
    | "shared-routing"
    | "adapter-routing"
    | "subscription-cli"
    | "credentialless"
    | "unproven";
  readonly routingMechanism?:
    | "direct_litellm"
    | "resolved_model_connection"
    | "agent_env"
    | "external_cli"
    | "credentialless"
    | "undetermined";
  readonly acceptedProviders: readonly string[];
  readonly modelNameSeparator?: string;
  readonly credentialChannel:
    | "model_connection"
    | "harbor_env"
    | "os_environ"
    | "scoped_env"
    | "undetermined";
  readonly sourceSha256?: string;
  readonly gatewayBlocker?: string;
  readonly gatewaySmokeProven?: boolean;
  readonly gatewaySmokeModel?: string;
  /** A retained gateway run against one self-hosted alias (ticket 144). It
   *  admits every connected alias for this harness, not just the proven one. */
  readonly selfHostedSmokeProven?: boolean;
  readonly selfHostedSmokeModel?: string;
  readonly evidenceFreshness: "fresh" | "stale" | "unavailable";
  readonly evidenceError?: string;
}

/** One runnable vault credential that can run an agent natively (a choice the
 *  caller makes, never a guess). */
export interface AgentCredentialOption {
  readonly credentialId: string;
  /** The vault row's provider, which may differ from the agent's primary route
   *  (grok-build: an xAI sign-in and OpenRouter keys on one row). */
  readonly provider?: CredentialProvider;
  readonly kind: CredentialKind;
  readonly source: CredentialSource;
  readonly label: string;
  readonly preferred: boolean;
  /** The launcher's pre-filled "max concurrent trials" suggestion; set only
   *  when `source` is "byo_oauth" (a subscription's own rate limiter caps it). */
  readonly defaultMaxConcurrency?: number;
}

/** A credential option with the catalog its credential path derives. */
export interface AgentCredentialChoice extends AgentCredentialOption {
  readonly modelCatalog: AgentModelCatalog;
}

/** What the roster list says of an agent: its final state and credential
 *  identity, with no model data (`AgentRosterEntry` adds that once picked). */
export interface AgentVerdict {
  readonly name: string;
  readonly state: "available" | "unavailable";
  readonly credentialProvider?: CredentialProvider;
  readonly credentialKinds: readonly CredentialKind[];
  readonly satisfyingCredentialId?: string;
  readonly satisfyingCredentialSource?: CredentialSource;
  /** Every runnable native credential; `credentialChoiceRequired` means none is
   *  preferred and the contributor picks one before a native run can start. */
  readonly credentialChoices?: readonly AgentCredentialOption[];
  readonly credentialChoiceRequired?: boolean;
  /** The pinned agent's user-facing tunables from Harbor's own declarations;
   *  the launcher renders one control per row (launch-options layer 3). */
  readonly launchOptions?: readonly LaunchOption[];
  /** The agent's registry row names a compaction setting, so a run on a model
   *  with a context window may be told to compact against it. */
  readonly compaction?: boolean;
  /** The context lengths that setting lands on; outside them nothing is sent. */
  readonly compactionLeastContext?: number;
  readonly compactionMostContext?: number | null;
  /** Server-authored and rendered verbatim; unavailable agents are visible
   *  because hiding one makes the remedy impossible to discover. */
  readonly reason?: string;
  readonly routing: HarnessRouting;
}

/** A list row this bundle could not read (a newer API's shape); shown, never run. */
export interface UnreadableAgent {
  readonly name: string;
  readonly error: string;
}

export interface AgentVerdictList {
  readonly verdicts: readonly AgentVerdict[];
  readonly unreadable: readonly UnreadableAgent[];
}

/** One agent read in full: the verdict plus every model list a pick needs. */
export interface AgentRosterEntry extends AgentVerdict {
  /** Client-only order of the actual request that produced this row. */
  readonly clientReadSequence?: number;
  /** The browser's clock when that read began. */
  readonly clientReadAt?: number;
  /** Client-only: a plugin hands its level straight to the CLI, so no model list bounds it. */
  readonly ownLevels?: boolean;
  readonly credentialChoices?: readonly AgentCredentialChoice[];
  /** Present only while version picking is on and the installer honors a pick. */
  readonly harnessVersions?: HarnessVersions;
  readonly modelCatalog: AgentModelCatalog;
  /** Current OpenRouter catalog routed through the proven platform gateway. */
  readonly gatewayModels?: AgentModelCatalog;
  /** The caller's connected self-hosted models this harness can run through the
   *  gateway. Absent without a retained proof or a connected server. */
  readonly selfHostedModels?: AgentModelCatalog;
  /** Additive funding routes; equal canonical models remain separate picks. */
  readonly modelRoutes?: readonly AgentModelRoute[];
  /** The release this row was read at; absent for the default (newest) read. */
  readonly listedVersion?: string;
  /** Set while a stored list is still being listed (`withListingWait`). */
  readonly listingWait?: ListingWait;
}

/** When a card began waiting on the main VM, and whether it gave up polling. */
export interface ListingWait {
  readonly since: number;
  readonly stalled: boolean;
}

/** One gateway route; it runs on a saved key of the caller's exactly when it names a credential. */
export interface AgentModelRoute {
  readonly provider?: CredentialProvider;
  readonly credentialId?: string;
  readonly credentialLabel?: string;
  readonly gateway: "litellm";
  readonly catalog: AgentModelCatalog;
}

export interface Page<T> {
  readonly items: readonly T[];
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
}

/* ── Tasks ────────────────────────────────────────────────────────────── */

export type TaskState =
  | "draft"
  | "validated"
  | "submitted"
  | "in_review"
  | "changes_requested"
  | "accepted"
  | "rejected";

/**
 * Where a task version came from. `"benchmark_reference"` is an imported
 * publication row, never a viewer's own work — review state and author
 * attribution both apply only to `"contributed"` tasks (SPEC §7, ticket
 * fix/benchmarks-hierarchy).
 */
export type TaskProvenance = "contributed" | "benchmark_reference";

/** Who may read a task version; only the owner reads a `private` one. */
export type TaskVisibility =
  | "private"
  | "shared"
  | "collaborative"
  | "rfq_submitted"
  | "benchmark"
  | "listed";
export type AuthorRunStatus =
  | "not_applicable"
  | "not_run"
  | "running"
  | "failed"
  | "cancelled"
  | "completed";

/**
 * One fact about the validity gate (SPEC §3.4 — nop 0.0 / oracle 1.0, plus
 * the check rung Harbor calls `analyze` phase (a)).
 *
 * Facts, not one verdict (ticket 135, principal 2026-08-26: "many users will
 * collectively run a task with many models — a singular gate outcome doesn't
 * fit the platform model"). Each entry carries its own state, so a task whose
 * nop has run and whose check has not says exactly that instead of collapsing
 * to a single chip.
 *
 * `kind` is what keeps canary out of the verdict. It is contamination
 * provenance, not a check anyone passes or fails — imports legitimately lack
 * ours — so it renders as neutral information and is excluded from "is this
 * gate satisfied".
 */
export interface QualityCheckCriterion {
  readonly id: string;
  readonly outcome: "pass" | "fail" | "not_applicable";
  readonly explanation: string | null;
}

export interface QualityCheckReport {
  readonly agent: string;
  readonly model: string;
  readonly criteria: readonly QualityCheckCriterion[];
}

export type GateCheckId = "schema" | "canary" | "nop" | "oracle" | "check";

export interface GateCheck {
  readonly id: GateCheckId;
  readonly label: string;
  /**
   * `not_run` is not `fail`: a rung that has never been asked has told us
   * nothing, and drawing it as a failure is what made the old panel read like
   * every task was broken.
   */
  readonly status: "not_run" | "running" | "pass" | "fail" | "void";
  /** `info` facts are provenance, never conjuncts of the gate verdict. */
  readonly kind: "check" | "info";
  readonly detail?: string;
  /**
   * Whether this rung has never been recorded and can therefore be offered as
   * a first-run option. A clean prior result makes re-running it pointless
   * (principal, 2026-08-26), so the button gives way to the result.
   */
  readonly offerable?: boolean;
  /** The retained trial backing a completed task quality report. */
  readonly trialId?: string;
  /** The durable job backing this rung's latest lifecycle state. */
  readonly jobId?: string;
  /** Server-owned provider label, including a remote region when recorded. */
  readonly executionLane?: string;
  /** Normalized criterion evidence; raw/private trial payloads stay elsewhere. */
  readonly report?: QualityCheckReport;
}

/** A catalog app installed into the agent container (SPEC §5.3). */
export interface AppRef {
  readonly id: string;
  readonly name: string;
  /** Present only when the catalog detail API has supplied it. */
  readonly image?: string;
  /** Present only when the catalog detail API has supplied it. */
  readonly stateful?: boolean;
}

/** The complete authoring surface shared by immutable tasks and draft revisions. */
export interface AuthoringDocument {
  readonly instruction: string;
}

export interface Task {
  readonly id: string;
  readonly org: string;
  readonly name: string;
  readonly version: string;
  /** Content digest — `sha256:<hex>`, per Harbor's DatasetTaskRef. */
  readonly digest: string;
  readonly title: string;
  readonly instruction: string;
  readonly domain: string | null;
  readonly category?: string | null;
  /** The task's tags; optional because fixtures and draft reads carry none. */
  readonly tags?: readonly string[];
  readonly state: TaskState;
  readonly harborVersion: string;
  readonly contributorId: string;
  readonly updatedAt: string;
  readonly apps: readonly AppRef[];
  readonly gate: readonly GateCheck[];
  /**
   * The server's own reading of the gate row, demoted to a footnote (ticket
   * 135 ruling 12: the singular outcome stays on the wire as derived data and
   * the UI stops leading with it). Carried rather than re-derived from
   * `gate`, so the button that blocks Submit and the database that defines
   * `passed` cannot drift. Optional because fixtures and list rows have no
   * gate row to read it from.
   */
  readonly gateOutcome?: string | null;
  /** The server's `passed`, the same generated column Submit is gated on. */
  readonly gatePassed?: boolean;
  /** The gate row's rung rewards and canary; null while no gate row exists. */
  readonly gateEvidence?: TaskGateEvidence | null;
  /** What the newest gate run's start did; null for anyone but the author or an admin. */
  readonly gateStart?: GateStart | null;
  /** Exact authored revision run state; original benchmark references are exempt. */
  readonly authorRunStatus?: AuthorRunStatus | null;
  readonly provenance: TaskProvenance;
  /** Optional because fixtures and list rows predate it; the workspace read carries it. */
  readonly visibility?: TaskVisibility;
  /** The workspace read's `can_edit`: the current version, and the caller may edit it. */
  readonly canEdit?: boolean;
  readonly canSavePrivate?: boolean;
  readonly canRun?: boolean;
  /** `may_run_task`: the caller may start the task's nop/oracle gate. */
  readonly canRunGate?: boolean;
  /** Where the task's bytes are stored; a draft untouched since this version has it as its manifest. */
  readonly archiveDigest?: string | null;
  /** The workspace read's raw task.toml and its parsed form; null when it no longer parses. */
  readonly taskToml?: string;
  readonly config?: Readonly<Record<string, JsonValue>> | null;
  readonly verifierModes?: VerifierModes | null;
  /** The log file the task names with `[metadata.ge] live_log`; null when it names none. */
  readonly liveLog?: string | null;
  /** A lineage digest marks a fork even when its origin is private to someone else. */
  readonly isFork?: boolean;
  /** A fork's origin versions; null on a non-fork or an origin the reader cannot open. */
  readonly forkOrigin?: ForkOrigin | null;
}

/** The origin version a fork follows (a catch-up's, else the one it came from), and the
 * origin's newest accepted version above it the reader may open; null while current. */
export interface ForkOrigin {
  readonly version: number;
  readonly latestVersion: number | null;
  /** The reader owns this fork's newest version and may run `latestVersion`, so may update. */
  readonly canUpdate: boolean;
}

/** Who changed a file an update touches; a conflict takes the origin's copy unless kept. */
export type ForkUpdateSource = "origin" | "fork" | "conflict";

/** `GET /custom-benchmarks/{id}/behind-forks`: a member the reader may update, and the
 *  origin versions the update moves between. */
export interface BehindFork {
  readonly taskId: string;
  readonly org: string;
  readonly name: string;
  readonly fromVersion: number;
  readonly toVersion: number;
}

/** `GET /forks/{id}/update`: the origin versions an update moves between, and its files. */
export interface ForkUpdatePlan {
  readonly fromVersion: number;
  readonly toVersion: number;
  readonly files: readonly { readonly path: string; readonly source: ForkUpdateSource }[];
}

/** What a run's start did, part by part; *log* holds the last lines of what was not up. */
export interface GateStart {
  readonly containers: readonly {
    readonly service: string;
    readonly state: string;
    readonly health: string;
    readonly exitCode: number | null;
    readonly up: boolean;
    readonly grader: boolean;
    readonly log: readonly string[];
  }[];
  readonly startup: {
    readonly passed: boolean;
    readonly error: string | null;
    readonly log: readonly string[];
  } | null;
  readonly collectors: readonly {
    readonly service: string;
    readonly command: string;
    readonly exitCode: number | null;
    readonly error: string | null;
    readonly log: readonly string[];
  }[];
  readonly missingFiles: readonly string[];
}

/** What the gate row recorded for its no-op and oracle rungs and the canary. */
export interface TaskGateEvidence {
  readonly nopReward: number | null;
  readonly oracleReward: number | null;
  readonly canaryPresent: boolean;
}

/** Harbor's resolved verifier mode for the task and each `[[steps]]` entry, by index. */
export interface VerifierModes {
  readonly task: "shared" | "separate";
  readonly steps: readonly ("shared" | "separate")[];
}

export interface TaskSummary {
  readonly id: string;
  readonly org: string;
  readonly name: string;
  readonly title: string;
  readonly domain: string | null;
  readonly category?: string | null;
  readonly state: TaskState;
  readonly version: string;
  readonly updatedAt: string;
  /** Absent until the task-list API publishes an authoritative count. */
  readonly criteriaCount: number | null;
  readonly lastScore: number | null;
  readonly provenance: TaskProvenance;
}

export type ComparisonMeasurement =
  | { readonly status: "measured"; readonly summary: string }
  | { readonly status: "not_measured" };

export interface ForkComparisonSide {
  readonly label: string;
  readonly digest: string;
  readonly bundle: {
    readonly instruction: string;
    readonly criteria: CriteriaSet;
    readonly taskToml: string;
    readonly apps: readonly string[];
  };
  readonly instruments: {
    readonly gate: ComparisonMeasurement;
    readonly criterionResults: ComparisonMeasurement;
    readonly hintCurve: ComparisonMeasurement;
    readonly failureAttribution: ComparisonMeasurement;
  };
}

export interface TextDiffLine {
  readonly kind: "unchanged" | "added" | "removed";
  readonly value: string;
}

export interface TextFieldDiff {
  readonly status: "changed" | "unchanged";
  readonly lines: readonly TextDiffLine[];
}

export interface CriterionFieldDiff {
  readonly field: Exclude<keyof Criterion, "id">;
  readonly parent: string;
  readonly fork: string;
}

export interface CriterionDiff {
  readonly id: string;
  readonly status: "added" | "removed" | "changed";
  readonly fields: readonly CriterionFieldDiff[];
}

export interface ForkBundleDiff {
  readonly instruction: TextFieldDiff;
  readonly criteria: {
    readonly status: "changed" | "unchanged";
    readonly changes: readonly CriterionDiff[];
    readonly documents?: readonly { readonly path: string; readonly status: "added" | "removed" | "changed"; readonly diff: TextFieldDiff }[];
  };
  readonly taskToml: TextFieldDiff & {
    readonly identityChange?: {
      readonly parent: string;
      readonly fork: string;
    };
  };
  readonly apps: {
    readonly status: "changed" | "unchanged";
    readonly added: readonly string[];
    readonly removed: readonly string[];
  };
}

export interface ForkComparison {
  readonly draftId: string;
  readonly parent: ForkComparisonSide;
  readonly fork: ForkComparisonSide;
  readonly diff: ForkBundleDiff;
  readonly gateRun: {
    readonly revisionId: string;
    readonly estimatedUsd: number;
    readonly active: boolean;
  };
}

export type ComparisonGateRunErrorCode =
  | "spend_refused"
  | "credential_conflict"
  | "gate_run_refused"
  | "owner_keys_revalidation_unavailable"
  | "lane_refused"
  | "stale_revision"
  | "unknown";

export class ComparisonGateRunError extends Error {
  constructor(
    message: string,
    readonly code: ComparisonGateRunErrorCode,
    readonly remedy: string,
  ) {
    super(message);
    this.name = "ComparisonGateRunError";
  }
}

/* ── Criteria (rewardkit `tests/`, SPEC §5.2) ─────────────────────────── */

/**
 * `programmatic` = a `.py` file calling rk built-ins or a custom `@criterion`.
 * `judge` = a `.toml` rubric driving an LLM or agent judge.
 */
export type CriterionKind = "programmatic" | "judge";

export interface JudgeRubric {
  /** RewardKit's supported rubric result shape. */
  readonly type: "binary" | "likert" | "numeric";
  readonly judge: string;
  readonly prompt: string;
  readonly files?: readonly string[];
  readonly negated?: boolean;
  readonly optional?: boolean;
}

export type JsonValue =
  | string
  | number
  | boolean
  | null
  | readonly JsonValue[]
  | { readonly [key: string]: JsonValue };

export interface Criterion {
  readonly id: string;
  readonly statement: string;
  readonly kind: CriterionKind;
  readonly weight: number;
  /** Path inside the bundle's `tests/` tree, e.g. `tests/ledger/ties.py`. */
  readonly path: string;
  /**
   * Rewardkit subdirectory = named reward dimension. Top-level criteria
   * report a dimension of `""`.
   */
  readonly dimension: string;
  /** Built-in or custom reward function name (`rk.file_exists`, …). */
  readonly fn: string;
  /** Free-form per-function config, rendered as a key/value table. */
  readonly config: Readonly<Record<string, JsonValue>>;
  readonly rubric?: JudgeRubric;
  readonly shared?: boolean;
  readonly editable?: boolean;
}

/** `tests/reward.toml` — how the dimension's criteria combine. */
export type Aggregation =
  | "weighted_mean"
  | "all_pass"
  | "any_pass"
  | "threshold"
  | "required_pass"
  | "reported";

export interface CriteriaSet {
  readonly rubricDocuments?: readonly { readonly path: string; readonly content: string }[];
  readonly aggregation: Aggregation;
  readonly criteria: readonly Criterion[];
}

/* ── Trials + transcripts (Harbor TrialResult) ────────────────────────── */

/**
 * `output` is raw agent stdout — the streaming floor Harbor writes for every
 * agent as `agent/<agent>.txt`, which has no steps to speak of because nobody
 * parsed it. It renders as a terminal pane rather than a step row (principal
 * ruling, 2026-08-27: "Raw agent output renders as a terminal-style monospace
 * pane; structured agents keep step rows"), and it is never filtered: hiding
 * the only thing a floor-streamed agent ever says is how "live preview
 * unsupported" felt true for every agent but codex.
 */
/** `think` is the agent's own narration; `reasoning` is its thinking (414). */
export type StepKind =
  | "setup"
  | "tool"
  | "think"
  | "reasoning"
  | "final"
  | "error"
  | "output";

export interface TranscriptStep {
  readonly id: string;
  readonly kind: StepKind;
  readonly name: string;
  readonly detail: string;
  readonly durationMs: number;
  readonly tokens?: {
    readonly input?: number;
    readonly output?: number;
    readonly thinking?: number;
  };
  readonly payload?: string;
  /** The ATIF step this row came from; several rows can share one (414). */
  readonly stepId?: number;
  /** Tool rows: the call's input, pretty-printed, and its result text. */
  readonly input?: string;
  readonly result?: string;
  /** Tool rows: the result reads as a failure. */
  readonly failed?: boolean;
  /** The user cancelled this row's step; one row of the step carries it (STA-1462). */
  readonly cancelled?: boolean;
  /** When the step was written or, failing that, when the tail first saw it. */
  readonly timestamp?: string;
}

export type TrialStatus = "queued" | "running" | "complete" | "error";

/** One job's reviewed judge selectors (430); `model`/`effort` are absent when
 *  the judge backend takes none (most judges take no explicit model). */
export interface JudgeSelectors {
  readonly backend: string;
  readonly model: string | null;
  readonly effort: string | null;
}

export interface Transcript {
  readonly trialId: string;
  /** The reference the page streams this run by, or did; rows with the same one are the same run, whatever their id. */
  readonly continues?: string;
  /** Authoritative task name retained with the trial, when available. */
  readonly taskName?: string | null;
  readonly agent: string;
  /** Null for a team run with no model recorded for it: each seat ran its own. */
  readonly model: string | null;
  /** The model the CLI actually ran, from its trajectory (191); null when unattested. */
  readonly resolvedModel?: string | null;
  /** Harbor's agent version: the pinned release, else the one it detected. */
  readonly agentVersion?: string | null;
  /** The CLI's own trajectory report; null where it only echoes a pin. */
  readonly reportedAgentVersion?: string | null;
  /** A pinned release checked against that report; null when unpinned. */
  readonly agentVersionCheck?: "match" | "mismatch" | "unverified" | null;
  readonly modelProvider: string | null;
  /** The launch snapshot's credential tier (430); `unknown` when unrecorded. */
  readonly credentialSource: CredentialSource;
  /** This trial's own job judge selectors (430); null when it ran no judge. */
  readonly judge: JudgeSelectors | null;
  readonly status: TrialStatus;
  /** False for a redacted public benchmark trial that this viewer does not own. */
  readonly canAnalyze?: boolean;
  // Review (2026-11-19), shown invalid: a leading issue number is this file's
  // doc-comment idiom (`/** 166: …` below), which Code rule 1 says to match.
  /** #2281: the viewer can open the agent-tree folder this regraded trial came from. */
  readonly agentPhaseFolder?: boolean;
  readonly startedAt: string;
  readonly durationMs: number;
  readonly retainedMetrics?: RetainedMetrics | null;
  /** Owner-only gateway cost for a live workflow session, when matched. */
  readonly gatewayCost?: GatewayCostSummary | null;
  /** Recorded agent model cost; null when unreported. */
  readonly costUsd: number | null;
  /** 166: set when the platform classified the attempt as failed before
      scoring (for example the agent never reached a model). */
  readonly attemptFailure?: AttemptFailure | null;
  /** How a team run ended; absent for any other run. */
  readonly ending?: {
    readonly teamEnded: string | null;
    readonly exceptionType: string | null;
    readonly message: string | null;
  } | null;
  readonly costMeasurementSource:
    | "harbor_context"
    | "atif_final_metrics"
    | "model_gateway_snapshot"
    | "uploader_estimate"
    | null;
  /** True for live runs that omit the cost field instead of showing "cost not retained". */
  readonly hideMissingCost?: boolean;
  readonly tokens: {
    readonly input: number | null;
    readonly cache: number | null;
    readonly output: number | null;
    readonly thinking?: number | null;
  };
  readonly steps: readonly TranscriptStep[];
  /** The execution lane the job ran on (docker, gcpbatch), when known. */
  readonly lane?: string | null;
  /** The Batch phase the live stream comes from, when known. */
  readonly phase?: string | null;
  /** How the live steps were produced: parsed rows or the raw floor (414). */
  readonly liveTier?: "incremental" | "snapshot" | "raw" | null;
  /** The job's terminal error, when the platform recorded one. */
  readonly terminalError?: string | null;
  /**
   * The agent's last word, promoted out of the timeline (ticket 140.A).
   *
   * Separate from the `final` step because the two answer different questions:
   * a trajectory whose last agent step also called a tool has no `final` row
   * at all, and that trajectory still ended with an answer somebody came to
   * read. Absent on the raw floor, where the whole stream is the output.
   */
  readonly finalAnswer?: string;
}

/* ── Grades (rewardkit reward-details.json + our GT layer) ────────────── */

export interface GradeEntry {
  readonly dimension: string;
  readonly criterionId: string;
  readonly criterionName?: string;
  readonly score: number | null;
  readonly weight: number;
  readonly status: "scored" | "errored";
  readonly description?: string;
  readonly error?: string;
  /** Why it failed. Present only on failures — this is the actionable bit. */
  readonly failureReason?: string;
  /** Judge reasoning or a programmatic check's observation. */
  readonly note?: string;
  /** Human GT grade, when one has been captured (SPEC §5.2 calibration). */
  readonly groundTruth?: number;
}

export interface GradeReport {
  readonly trialId: string;
  /** `reported` means Harbor supplied only the authoritative aggregate. */
  readonly aggregation: Aggregation | "reported";
  /** Weighted total in [0,1]. */
  readonly total: number;
  readonly reportedReward: number | null;
  readonly meanScore: number | null;
  readonly entries: readonly GradeEntry[];
}

/** Structured failure of an attempt: phase, stable code, bounded detail (166). */
export interface AttemptFailure {
  readonly phase: "agent" | "verifier" | null;
  readonly code: string;
  readonly message: string | null;
  readonly retryable: boolean;
}

export interface TrialSummary {
  readonly id: string;
  readonly taskId: string;
  readonly agent: string;
  readonly model: string;
  readonly status: TrialStatus;
  readonly score: number | null;
  readonly retainedMetrics?: RetainedMetrics | null;
  /** Recorded agent model cost; null when unreported. */
  readonly costUsd: number | null;
  /** Null while the trial is queued — never an empty string, which parses
      to NaN dates downstream (Devin, PR 101). */
  readonly startedAt: string | null;
}
export * from "./atif";
