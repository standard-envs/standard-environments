"use client";

import { useMemo } from "react";
import { z } from "zod";

import type { Credential } from "@/contracts";
import { ZERO_PENDING } from "@/lib/zero-connection";
import {
  type ZeroVaultCredential,
  useZeroVaultCredentials,
  useZeroVaultOptions,
} from "@/lib/zero-reads";

import {
  credentialFromWire,
  credentialOptionsFromWire,
  credentialUsageFromWire,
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

/** Zero carries timestamps in milliseconds. */
const dateFromZero = (value: number | null) => value === null ? null : new Date(value).toISOString();

/** Preserve the REST metadata shape without including its fingerprint. */
function metadataFromZero(row: ZeroVaultCredential, facts: DisplayFacts): Credential {
  const balance = balanceSchema.parse(row.vaultStatedBalance);
  const usable = row.displayUnusableReason === null;
  const gateway = usable && facts.gateway_env;
  return credentialFromWire(metadataSchema.parse({
    ...facts,
    credential_id: row.credentialId,
    provider: row.provider,
    kind: row.kind,
    label: row.label,
    hint: row.hint,
    health: row.displayHealth,
    usable,
    is_default: row.isDefault,
    unusable_reason: row.displayUnusableReason,
    gateway_env: gateway ? Object.fromEntries(
      Object.entries(gateway).map(([name, value]) => [
        name, value.replace("{credential_name}", () => row.label),
      ]),
    ) : null,
    admin_credential_id: row.adminCredentialId,
    stated_balance: balance?.amount,
    stated_balance_on: balance?.on,
    created_at: dateFromZero(row.createdAt),
    last_used_at: dateFromZero(row.lastUsedAt),
    expires_at: dateFromZero(row.expiresAt),
    revoked_at: dateFromZero(row.revokedAt),
  }));
}

/** Map the private Vault's ready, pending and fallback answers for useVault. */
export function useVaultReplica(userId: string, loadOptions: boolean, loadUsage: boolean) {
  const credentials = useZeroVaultCredentials(userId);
  const configuration = useZeroVaultOptions(!!userId);
  const rows = useMemo(() => Array.isArray(credentials)
    ? credentials.filter((row) => row.userId === userId)
    : undefined, [credentials, userId]);
  const deployment = configuration && typeof configuration === "object" && "displayFacts" in configuration
    ? configuration : undefined;
  const metadata = useMemo(() => {
    if (!rows) return credentials === ZERO_PENDING ? ZERO_PENDING : undefined;
    if (!rows.length) return [];
    if (!deployment) return configuration === ZERO_PENDING ? ZERO_PENDING : undefined;
    const facts = factsSchema.safeParse(deployment.displayFacts);
    if (!facts.success) return undefined;
    const answers: Credential[] = [];
    for (const row of rows) {
      const fact = facts.data[`${row.provider}:${row.kind}`];
      if (!fact) return undefined;
      answers.push(metadataFromZero(row, fact));
    }
    return answers;
  }, [configuration, credentials, deployment, rows]);
  const options = useMemo(() => {
    if (!loadOptions) return undefined;
    if (!deployment) return configuration === ZERO_PENDING ? ZERO_PENDING : undefined;
    return credentialOptionsFromWire(deployment.options);
  }, [configuration, deployment, loadOptions]);
  const usage = useMemo(() => {
    if (!loadUsage) return undefined;
    if (!rows) return credentials === ZERO_PENDING ? ZERO_PENDING : undefined;
    return credentialUsageFromWire(rows.flatMap((row) => row.vaultUsage === null ? [] : [row.vaultUsage]));
  }, [credentials, loadUsage, rows]);
  return { metadata, options, usage };
}
