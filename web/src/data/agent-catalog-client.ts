import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

export const AGENT_ORIGINS = ["benchmark_native", "harbor_native"] as const;
export const AGENT_STATUSES = [
  "discovered",
  "adapting",
  "validated",
  "blocked",
] as const;

const catalogWireSchema = z.object({
  schema_version: z.literal(1),
  items: z.array(
    z.object({
      id: z.string().regex(/^[a-z0-9][a-z0-9-]*$/),
      name: z.string().min(1),
      family: z.string().nullish(),
      origin: z.enum(AGENT_ORIGINS),
      description: z.string().nullish(),
      upstream_url: z.string().nullish(),
      upstream_revision: z.string().nullish(),
      source_paths: z.array(z.string()).nullish(),
      license: z.string().nullish(),
      benchmark_ids: z.array(z.string()).nullish(),
      status: z.enum(AGENT_STATUSES),
      blockers: z.array(z.string()).nullish(),
      runtime_requirements: z.array(z.string()).nullish(),
      docs_path: z.string().nullish(),
      evidence: z.array(z.string()).nullish(),
      variants: z.array(z.string()).nullish(),
      original_unavailable: z.string().nullable().optional(),
      adapter_unavailable: z.string().nullable().optional(),
    }),
  ),
});

/** Discovery is independent of the caller's runnable roster and credentials. */
export async function fetchAgentCatalog(signal?: AbortSignal) {
  const response = await fetch(`${API_BASE_URL}/agents/catalog`, {
    method: "GET",
    signal,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail =
      payload &&
      typeof payload === "object" &&
      "detail" in payload &&
      typeof payload.detail === "string"
        ? payload.detail
        : null;
    throw Object.assign(new Error(
      detail ?? `Agent catalog request failed with HTTP ${response.status}`,
    ), { status: response.status });
  }

  return agentCatalogFromWire(payload);
}

/** Decode the same catalog document from Zero or the stored REST endpoint. */
export function agentCatalogFromWire(payload: unknown) {
  const wire = catalogWireSchema.parse(payload);
  return {
    schemaVersion: wire.schema_version,
    items: wire.items.map((item) => ({
      id: item.id,
      name: item.name,
      family:
        item.family ??
        (item.origin === "harbor_native" ? "Harbor" : "Unclassified"),
      origin: item.origin,
      description: item.description ?? "",
      upstreamUrl: item.upstream_url ?? null,
      upstreamRevision: item.upstream_revision ?? null,
      sourcePaths: item.source_paths ?? [],
      license: item.license ?? null,
      benchmarkIds: item.benchmark_ids ?? [],
      status: item.status,
      blockers: item.blockers ?? [],
      runtimeRequirements: item.runtime_requirements ?? [],
      docsPath: item.docs_path ?? null,
      evidence: item.evidence ?? [],
      variants: item.variants ?? [],
      ...(item.original_unavailable !== undefined ? { originalUnavailable: item.original_unavailable } : {}),
      ...(item.adapter_unavailable !== undefined ? { adapterUnavailable: item.adapter_unavailable } : {}),
    })),
  };
}

export type AgentCatalogEntry = Awaited<
  ReturnType<typeof fetchAgentCatalog>
>["items"][number];
