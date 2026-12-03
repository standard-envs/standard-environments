"use client";

import { useState } from "react";
import type { ModelEndpoint } from "@/contracts";
import { findStudioLoadModel } from "./self-hosted";

type StudioModel = NonNullable<ReturnType<typeof findStudioLoadModel>>;

/** Keep selected Studio editors attached to their owned model through an alias refresh. */
export function useStudioModelBindings(
  endpoints: readonly ModelEndpoint[] | undefined,
  aliases: readonly (string | undefined)[],
  scope: string | undefined,
) {
  const [bindings, setBindings] = useState({ scope, models: new Map<string, {endpointId: string; modelId: string}>() });
  const models = new Map<string, StudioModel>();
  const active = endpoints?.filter((endpoint) => !endpoint.revokedAt) ?? [];
  for (const alias of aliases) {
    if (!alias) continue;
    const found = findStudioLoadModel(active, alias);
    if (found) {
      models.set(alias, found);
      continue;
    }
    const previous = bindings.scope === scope ? bindings.models.get(alias) : undefined;
    const endpoint = previous && active.find((candidate) => candidate.id === previous.endpointId);
    const model = endpoint && endpoint.models.find((candidate) => candidate.modelId === previous.modelId);
    if (endpoint && model?.loadOptions) {
      // Keep the selected alias until reconciliation updates the pick, without retaining stale endpoint facts.
      models.set(alias, { endpointId: endpoint.id, model: { ...model, gatewayAlias: alias } });
    }
  }
  const next = new Map([...models].map(([alias, found]) => [alias, {
    endpointId: found.endpointId, modelId: found.model.modelId,
  }]));
  if (bindings.scope !== scope || bindings.models.size !== next.size || [...next].some(([alias, model]) => {
    const previous = bindings.models.get(alias);
    return previous?.endpointId !== model.endpointId || previous.modelId !== model.modelId;
  })) setBindings({ scope, models: next });
  return models;
}
