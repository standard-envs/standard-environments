import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

/** `SpendLimitRead` as `routers/settings.py` returns it; null is no cap. */
const spendLimitWireSchema = z.object({
  max_spend_per_run_usd: z.number().positive().nullable(),
});

export interface SpendLimit {
  readonly maxSpendPerRunUsd: number | null;
}

const errorWireSchema = z.object({ detail: z.unknown() });

export class SpendLimitRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "SpendLimitRequestError";
  }
}

function requestError(payload: unknown, status: number): SpendLimitRequestError {
  const parsed = errorWireSchema.safeParse(payload);
  const detail = parsed.success ? parsed.data.detail : null;
  return new SpendLimitRequestError(
    typeof detail === "string" ? detail : `Spend limit request failed with HTTP ${status}`,
    status,
  );
}

async function spendLimitJson(init: RequestInit): Promise<SpendLimit> {
  const result = await fetch(`${API_BASE_URL}/settings/spend-limit`, init);
  const payload: unknown = await result.json().catch(() => null);
  if (!result.ok) throw requestError(payload, result.status);
  const wire = spendLimitWireSchema.parse(payload);
  return { maxSpendPerRunUsd: wire.max_spend_per_run_usd };
}

export function fetchSpendLimit(signal?: AbortSignal): Promise<SpendLimit> {
  return spendLimitJson({ signal });
}

export function writeSpendLimit(maxSpendPerRunUsd: number | null): Promise<SpendLimit> {
  return spendLimitJson({
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ max_spend_per_run_usd: maxSpendPerRunUsd }),
  });
}
