import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

/** `ApiKeyRead` as `routers/settings.py` returns it: never a secret or hash. */
const apiKeyWireSchema = z.object({
  prefix: z.string(),
  starts_with: z.string(),
  label: z.string().nullable(),
  created_at: z.string(),
  last_used_at: z.string().nullable(),
  expires_at: z.string().nullable(),
  revoked_at: z.string().nullable(),
  // Defaulted so a web deploy ahead of the API treats older rows as not gateway-ready.
  reaches_models: z.boolean().default(false),
});

export interface ApiKey {
  readonly prefix: string;
  /** How the key's text begins, with this deployment's configured key prefix. */
  readonly startsWith: string;
  readonly label: string | null;
  readonly createdAt: string;
  readonly lastUsedAt: string | null;
  readonly expiresAt: string | null;
  readonly revokedAt: string | null;
  /** True when the key has a minted, unreleased LiteLLM gateway key. */
  readonly reachesModels: boolean;
}

/** A new key: `key` is the only time its secret is ever shown. */
export interface CreatedApiKey {
  readonly key: string;
  readonly apiKey: ApiKey;
  /** False when the gateway did not take the key: it works for the API, not models. */
  readonly reachesModels: boolean;
  readonly gatewayBaseUrl: string | null;
}

/** A refused settings request, carrying the API's status and its `detail` message. */
export class SettingsRequestError extends Error {
  /** Keeps the API's status beside its message. */
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "SettingsRequestError";
  }
}

/** The API's snake_case key row, as the page's camelCase `ApiKey`. */
function fromWire(wire: z.infer<typeof apiKeyWireSchema>): ApiKey {
  return {
    prefix: wire.prefix,
    startsWith: wire.starts_with,
    label: wire.label,
    createdAt: wire.created_at,
    lastUsedAt: wire.last_used_at,
    expiresAt: wire.expires_at,
    revokedAt: wire.revoked_at,
    reachesModels: wire.reaches_models,
  };
}

/** One call under `/settings`; a refusal throws `SettingsRequestError` with the API's detail. */
async function settingsRequest(path: string, init: RequestInit): Promise<unknown> {
  const result = await fetch(`${API_BASE_URL}/settings${path}`, init);
  const payload: unknown = result.status === 204 ? null : await result.json().catch(() => null);
  if (!result.ok) {
    const detail = z.object({ detail: z.unknown() }).safeParse(payload);
    const message = detail.success && typeof detail.data.detail === "string"
      ? detail.data.detail
      : `Settings request failed with HTTP ${result.status}`;
    throw new SettingsRequestError(message, result.status);
  }
  return payload;
}

/** One call under `/settings/api-keys`. */
function apiKeysRequest(path: string, init: RequestInit): Promise<unknown> {
  return settingsRequest(`/api-keys${path}`, init);
}

/** The caller's live keys: the API leaves out revoked and expired ones. */
export async function fetchApiKeys(signal?: AbortSignal): Promise<ApiKey[]> {
  return z.array(apiKeyWireSchema).parse(await apiKeysRequest("", { signal })).map(fromWire);
}

/** Creates a key; the response is the only time its secret is shown. */
export async function createApiKey(label: string, expiresInDays: number): Promise<CreatedApiKey> {
  const payload = await apiKeysRequest("", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ label, expires_in_days: expiresInDays }),
  });
  const wire = z.object({
    key: z.string(),
    api_key: apiKeyWireSchema,
    // Defaulted so a web deploy ahead of the API never loses a just-made key.
    reaches_models: z.boolean().default(false),
    gateway_base_url: z.string().nullable().default(null),
  }).parse(payload);
  return {
    key: wire.key,
    apiKey: fromWire(wire.api_key),
    reachesModels: wire.reaches_models,
    gatewayBaseUrl: wire.gateway_base_url,
  };
}

/** Revokes one of the caller's keys by its prefix. */
export async function revokeApiKey(prefix: string): Promise<void> {
  await apiKeysRequest(`/${encodeURIComponent(prefix)}`, { method: "DELETE" });
}

/** `GatewayCallsSetting` from `routers/settings.py`: whether gateway calls are kept. */
const gatewayCallsSchema = z.object({ record: z.boolean() });

/** Whether the caller's gateway calls are kept as call records; on unless they turned it off. */
export async function fetchRecordGatewayCalls(signal?: AbortSignal): Promise<boolean> {
  return gatewayCallsSchema.parse(await settingsRequest("/gateway-calls", { signal })).record;
}

/** Turns call records on or off once the gateway has the change; records already kept stay. */
export async function saveRecordGatewayCalls(record: boolean): Promise<boolean> {
  const payload = await settingsRequest("/gateway-calls", {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ record }),
  });
  return gatewayCallsSchema.parse(payload).record;
}

/** The exact durable request generation; null means the caller has never requested deletion. */
const gatewayCallDeletionSchema = z.union([
  z.object({ requested: z.literal(false), pending: z.literal(false), generation: z.null() }),
  z.object({ requested: z.literal(true), pending: z.boolean(), generation: z.number().int() }),
]);
export type GatewayCallDeletionStatus = z.infer<typeof gatewayCallDeletionSchema>;

/** Read the caller's latest durable call-record deletion request. */
export async function fetchGatewayCallDeletion(signal?: AbortSignal): Promise<GatewayCallDeletionStatus> {
  return gatewayCallDeletionSchema.parse(await settingsRequest("/gateway-calls/deletion", { signal }));
}

/** Ask to delete saved records through now, returning the generation committed by this request. */
export async function requestGatewayCallDeletion(): Promise<GatewayCallDeletionStatus> {
  return gatewayCallDeletionSchema.parse(await settingsRequest("/gateway-calls/deletion", { method: "POST" }));
}

/** `GatewayCallRecordRead` as `routers/gateway_calls.py` returns it (metadata only). */
const gatewayCallRecordWireSchema = z.object({
  call_id: z.string(),
  key_kind: z.string(),
  se_key_prefix: z.string().nullable().default(null),
  job_id: z.string().nullable().default(null),
  trial_id: z.string().nullable().default(null),
  saved_key: z.string().nullable().default(null),
  session: z.string().nullable().default(null),
  agent: z.string().nullable().default(null),
  parent_agent: z.string().nullable().default(null),
  trace_id: z.string().nullable().default(null),
  traceparent: z.string().nullable().default(null),
  model: z.string().nullable().default(null),
  provider: z.string().nullable().default(null),
  status: z.string(),
  error_code: z.string().nullable().default(null),
  started_at: z.string().nullable().default(null),
  first_token_at: z.string().nullable().default(null),
  ended_at: z.string().nullable().default(null),
  duration_ms: z.number().nullable().default(null),
  prompt_tokens: z.number().nullable().default(null),
  completion_tokens: z.number().nullable().default(null),
  cache_read_tokens: z.number().nullable().default(null),
  cache_write_tokens: z.number().nullable().default(null),
  cost_usd: z.number().nullable().default(null),
  size_bytes: z.number().nullable().default(null),
  created_at: z.string(),
});

/** `GatewayCallRecordPage` from `GET /settings/gateway-calls/records`. */
const gatewayCallRecordPageWireSchema = z.object({
  items: z.array(gatewayCallRecordWireSchema),
  limit: z.number().int(),
  next_cursor: z.string().nullable().default(null),
});

/** One indexed gateway call owned by the caller. */
export interface GatewayCallRecord {
  readonly callId: string;
  readonly keyKind: string;
  readonly seKeyPrefix: string | null;
  readonly savedKey: string | null;
  readonly session: string | null;
  readonly model: string | null;
  readonly provider: string | null;
  readonly status: string;
  readonly errorCode: string | null;
  readonly startedAt: string | null;
  readonly firstTokenAt: string | null;
  readonly endedAt: string | null;
  readonly durationMs: number | null;
  readonly promptTokens: number | null;
  readonly completionTokens: number | null;
  readonly cacheReadTokens: number | null;
  readonly cacheWriteTokens: number | null;
  readonly costUsd: number | null;
  readonly sizeBytes: number | null;
  readonly createdAt: string;
}

/** One keyset-paginated page of indexed gateway call records. */
export interface GatewayCallRecordPage {
  readonly items: readonly GatewayCallRecord[];
  readonly limit: number;
  readonly nextCursor: string | null;
}

/** Owner-scoped query parameters for `GET /settings/gateway-calls/records`. */
export interface GatewayCallRecordsParams {
  readonly seKeyPrefix: string;
  readonly runSummaryId: string;
  readonly order?: "asc" | "desc";
  readonly limit?: number;
  readonly cursor?: string;
}

/** Map a snake_case call record from `/settings/gateway-calls/records` to camelCase. */
function callRecordFromWire(wire: z.infer<typeof gatewayCallRecordWireSchema>): GatewayCallRecord {
  return {
    callId: wire.call_id,
    keyKind: wire.key_kind,
    seKeyPrefix: wire.se_key_prefix,
    savedKey: wire.saved_key,
    session: wire.session,
    model: wire.model,
    provider: wire.provider,
    status: wire.status,
    errorCode: wire.error_code,
    startedAt: wire.started_at,
    firstTokenAt: wire.first_token_at,
    endedAt: wire.ended_at,
    durationMs: wire.duration_ms,
    promptTokens: wire.prompt_tokens,
    completionTokens: wire.completion_tokens,
    cacheReadTokens: wire.cache_read_tokens,
    cacheWriteTokens: wire.cache_write_tokens,
    costUsd: wire.cost_usd,
    sizeBytes: wire.size_bytes,
    createdAt: wire.created_at,
  };
}

let gatewayRecordsTail: Promise<void> = Promise.resolve();

/** Serialize `/records` reads per tab (API admits at most 2 concurrent reads/user) while honoring aborts. */
function enqueueGatewayRecordsRead<T>(run: () => Promise<T>, signal?: AbortSignal): Promise<T> {
  if (signal?.aborted) return Promise.reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
  const waitForTurn = gatewayRecordsTail;
  let release!: () => void;
  const nextTurn = new Promise<void>((resolve) => { release = resolve; });
  gatewayRecordsTail = waitForTurn.then(() => nextTurn);
  return new Promise<T>((resolve, reject) => {
    let settled = false;
    /** Reject immediately and release the queued slot if aborted before the fetch starts. */
    const onAbort = () => {
      if (settled) return;
      settled = true;
      release();
      reject(signal?.reason ?? new DOMException("Aborted", "AbortError"));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
    void waitForTurn.then(async () => {
      signal?.removeEventListener("abort", onAbort);
      if (settled) return;
      if (signal?.aborted) {
        settled = true;
        release();
        reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
        return;
      }
      try {
        const value = await run();
        if (!settled) { settled = true; resolve(value); }
      } catch (error: unknown) {
        if (!settled) { settled = true; reject(error); }
      } finally {
        release();
      }
    });
  });
}

/** Read one owner-scoped page of indexed calls for a run summary. */
export function fetchGatewayCallRecords(
  params: GatewayCallRecordsParams,
  signal?: AbortSignal,
): Promise<GatewayCallRecordPage> {
  return enqueueGatewayRecordsRead(async () => {
    const query = new URLSearchParams({
      se_key_prefix: params.seKeyPrefix,
      run_summary_id: params.runSummaryId,
      order: params.order ?? "asc",
      limit: String(params.limit ?? 50),
    });
    if (params.cursor) query.set("cursor", params.cursor);
    const payload = await settingsRequest(`/gateway-calls/records?${query.toString()}`, { signal });
    const wire = gatewayCallRecordPageWireSchema.parse(payload);
    return {
      items: wire.items.map(callRecordFromWire),
      limit: wire.limit,
      nextCursor: wire.next_cursor,
    };
  }, signal);
}
