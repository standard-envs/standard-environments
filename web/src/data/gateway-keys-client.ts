import { z } from "zod";

import { settingsKeyRequest } from "./api-keys-client";

/** `GatewayKeyRead` as `routers/settings.py` returns it: never the key's text. */
const gatewayKeyWireSchema = z.object({
  key_id: z.string(),
  label: z.string(),
  credential_id: z.string(),
  credential_label: z.string().nullable(),
  provider: z.string(),
  last_four: z.string(),
  created_at: z.string(),
  expires_at: z.string(),
});

const listingWireSchema = z.object({
  enabled: z.boolean(),
  base_url: z.string().nullable(),
  credentials: z.array(
    z.object({
      credential_id: z.string(),
      label: z.string().nullable(),
      provider: z.string(),
      hint: z.string(),
    }),
  ),
  items: z.array(gatewayKeyWireSchema),
});

export interface GatewayKey {
  readonly keyId: string;
  readonly label: string;
  readonly credentialId: string;
  readonly credentialLabel: string | null;
  readonly provider: string;
  readonly lastFour: string;
  readonly createdAt: string;
  readonly expiresAt: string;
}

/** A saved API key a new gateway key can be made on. */
export interface GatewayKeyOption {
  readonly credentialId: string;
  readonly label: string | null;
  readonly provider: string;
  readonly hint: string;
}

export interface GatewayKeyListing {
  /** False when this deployment does not allow user-funded gateway calls. */
  readonly enabled: boolean;
  readonly baseUrl: string | null;
  readonly credentials: readonly GatewayKeyOption[];
  readonly items: readonly GatewayKey[];
}

/** A new key: this response is the only time its text or lines are ever shown. */
export interface CreatedGatewayKey {
  readonly key: string;
  readonly gatewayKey: GatewayKey;
  readonly env: readonly { readonly name: string; readonly value: string }[];
}

/** The API's snake_case key row, as the page's camelCase `GatewayKey`. */
function fromWire(wire: z.infer<typeof gatewayKeyWireSchema>): GatewayKey {
  return {
    keyId: wire.key_id,
    label: wire.label,
    credentialId: wire.credential_id,
    credentialLabel: wire.credential_label,
    provider: wire.provider,
    lastFour: wire.last_four,
    createdAt: wire.created_at,
    expiresAt: wire.expires_at,
  };
}

/** The caller's working keys, what can back a new one, and the address to call. */
export async function fetchGatewayKeys(signal?: AbortSignal): Promise<GatewayKeyListing> {
  const wire = listingWireSchema.parse(await settingsKeyRequest("gateway-keys", "", { signal }));
  return {
    enabled: wire.enabled,
    baseUrl: wire.base_url,
    credentials: wire.credentials.map((option) => ({
      credentialId: option.credential_id,
      label: option.label,
      provider: option.provider,
      hint: option.hint,
    })),
    items: wire.items.map(fromWire),
  };
}

/** Makes a key on one saved API key; the response is the only time its text is shown. */
export async function createGatewayKey(
  label: string,
  credentialId: string,
  expiresInDays: number,
): Promise<CreatedGatewayKey> {
  const payload = await settingsKeyRequest("gateway-keys", "", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ label, credential_id: credentialId, expires_in_days: expiresInDays }),
  });
  const wire = z
    .object({
      key: z.string(),
      gateway_key: gatewayKeyWireSchema,
      env: z.array(z.object({ name: z.string(), value: z.string() })),
    })
    .parse(payload);
  return { key: wire.key, gatewayKey: fromWire(wire.gateway_key), env: wire.env };
}

/** Revokes one of the caller's keys by its id. */
export async function revokeGatewayKey(keyId: string): Promise<void> {
  await settingsKeyRequest("gateway-keys", `/${encodeURIComponent(keyId)}`, { method: "DELETE" });
}
