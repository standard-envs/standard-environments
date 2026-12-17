"use client";

import { useMemo } from "react";
import { z } from "zod";

import type { Credential, ModelEndpoint } from "@/contracts";
import { ZERO_PENDING } from "@/lib/zero-connection";
import {
  type ZeroVaultCredential,
  isZeroRevoked,
  useZeroVaultCredentials,
  useZeroVaultEndpoints,
  useZeroVaultOptions,
} from "@/lib/zero-reads";

import {
  credentialFromWire,
  endpointFromWire,
  endpointWireSchema,
  credentialOptionsWireSchema,
  credentialUsageListWireSchema,
  credentialWireSchema,
} from "./client";

const factsSchema = z.record(z.string(), credentialWireSchema.pick({
  credential_source: true,
  default_max_concurrency: true,
  gateway_env: true,
  lists_models: true,
}));
const balanceSchema = z.object({ amount: z.string(), on: z.iso.date() }).nullable();
const metadataSchema = credentialWireSchema.omit({ fingerprint: true });
type DisplayFacts = z.infer<typeof factsSchema>[string];

/** Convert valid millisecond timestamps and leave invalid inputs for metadata validation. */
function dateFromZero(value: number | null): string | number | null {
  if (value === null) return null;
  const date = new Date(value);
  return Number.isFinite(date.valueOf()) ? date.toISOString() : value;
}

/** Preserve the REST metadata shape without including its fingerprint. */
function metadataFromZero(row: ZeroVaultCredential, facts: DisplayFacts): Credential | undefined {
  const parsedBalance = balanceSchema.safeParse(row.vaultStatedBalance);
  if (!parsedBalance.success) return undefined;
  const balance = parsedBalance.data;
  const usable = row.displayUnusableReason === null;
  const gateway = usable && facts.gateway_env;
  const parsed = metadataSchema.safeParse({
    ...facts,
    credential_id: row.credentialId,
    provider: row.provider,
    kind: row.kind,
    label: row.label,
    hint: row.hint,
    // Review, shown invalid: the control worker runs credential_display_deadlines,
    // which writes expiry transitions to this row without an API request.
    health: row.displayHealth,
    usable,
    is_default: row.isDefault,
    unusable_reason: row.displayUnusableReason,
    gateway_env: gateway ? Object.fromEntries(
      Object.entries(gateway).map(/** Fill the credential label in each copy template. */ ([name, value]) => [
        name, value.replace("{credential_name}", /** Keep dollar sequences in labels literal. */ () => row.label),
      ]),
    ) : null,
    proxy_url: row.proxyUrl,
    tailnet_id: row.tailnetId,
    admin_credential_id: row.adminCredentialId,
    stated_balance: balance?.amount,
    stated_balance_on: balance?.on,
    created_at: dateFromZero(row.createdAt),
    last_used_at: dateFromZero(row.lastUsedAt),
    expires_at: dateFromZero(row.expiresAt),
    revoked_at: dateFromZero(row.revokedAt),
  });
  return parsed.success ? credentialFromWire(parsed.data) : undefined;
}

/** Map the private Vault's ready, pending and fallback answers for useVault. */
export function useVaultReplica(userId: string, loadOptions: boolean, loadUsage: boolean) {
  const credentials = useZeroVaultCredentials(userId);
  const endpointRows = useZeroVaultEndpoints(userId);
  const configuration = useZeroVaultOptions(!!userId);
  const rows = useMemo(/** Keep this viewer's rows isolated. */ () => Array.isArray(credentials)
    ? credentials.filter(/** Exclude a row delivered for another viewer. */ (row) => row.userId === userId)
    : undefined, [credentials, userId]);
  const deployment = configuration && typeof configuration === "object" && "displayFacts" in configuration
    ? configuration : undefined;
  const metadata = useMemo(/** Invalid replica metadata asks the existing REST query to answer. */ () => {
    if (isZeroRevoked(credentials)) {
      return isZeroRevoked(configuration) && configuration.zeroReadRevokedAt > credentials.zeroReadRevokedAt
        ? configuration : credentials;
    }
    if (!rows) return credentials === ZERO_PENDING ? ZERO_PENDING : undefined;
    if (!rows.length) return [];
    if (isZeroRevoked(configuration)) return configuration;
    if (!deployment) return configuration === ZERO_PENDING ? ZERO_PENDING : undefined;
    const facts = factsSchema.safeParse(deployment.displayFacts);
    if (!facts.success) return undefined;
    const answers: Credential[] = [];
    for (const row of rows) {
      const fact = facts.data[`${row.provider}:${row.kind}`];
      if (!fact) return undefined;
      const answer = metadataFromZero(row, fact);
      if (!answer) return undefined;
      answers.push(answer);
    }
    return answers;
  }, [configuration, credentials, deployment, rows]);
  const options = useMemo(/** Validate the deployment payload against this browser's option contract. */ () => {
    if (!loadOptions) return undefined;
    if (isZeroRevoked(configuration)) return configuration;
    if (!deployment) return configuration === ZERO_PENDING ? ZERO_PENDING : undefined;
    const parsed = credentialOptionsWireSchema.safeParse(deployment.options);
    return parsed.success ? parsed.data : undefined;
  }, [configuration, deployment, loadOptions]);
  const usage = useMemo(/** A malformed saved report falls back as a whole feed. */ () => {
    if (!loadUsage) return undefined;
    if (isZeroRevoked(credentials)) return credentials;
    if (!rows) return credentials === ZERO_PENDING ? ZERO_PENDING : undefined;
    const parsed = credentialUsageListWireSchema.safeParse(rows.flatMap(
      /** A cleared report has no answer to display. */ (row) => row.vaultUsage === null ? [] : [row.vaultUsage],
    ));
    return parsed.success ? parsed.data : undefined;
  }, [credentials, loadUsage, rows]);
  const endpoints = useMemo(/** Reuse REST decoding after overlaying the projected label and liveness. */ () => {
    if (isZeroRevoked(endpointRows)) return endpointRows;
    if (!Array.isArray(endpointRows)) return endpointRows === ZERO_PENDING ? ZERO_PENDING : undefined;
    const answers: ModelEndpoint[] = [];
    for (const row of endpointRows) {
      if (row.userId !== userId || row.revokedAt !== null) continue;
      if (!row.display || typeof row.display !== "object" || Array.isArray(row.display)) return undefined;
      const parsed = endpointWireSchema.safeParse({
        ...row.display,
        ...(typeof row.label === "string" ? {label: row.label} : {}),
        endpoint_id: row.endpointId,
        created_at: dateFromZero(row.createdAt),
        status: row.status,
        last_seen_at: dateFromZero(row.lastSeenAt),
        revoked_at: dateFromZero(row.revokedAt),
      });
      if (!parsed.success) return undefined;
      answers.push(endpointFromWire(parsed.data));
    }
    return answers;
  }, [endpointRows, userId]);
  return { metadata, options, usage, endpoints };
}
