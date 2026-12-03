"use client";

import { useState } from "react";
import type { EndpointModel, ModelEndpoint } from "@/contracts";

interface AliasHandoff {
  readonly endpointId: string;
  readonly previousAlias: string;
  readonly model: EndpointModel;
}

/** Bridge an authorized alias replacement until the owner's endpoint feed advances. */
export function useStudioAliasHandoff(
  liveEndpoints: readonly ModelEndpoint[],
  aliases: readonly (string | undefined)[],
  scope: string,
) {
  const [saved, setSaved] = useState({ scope, models: [] as readonly AliasHandoff[] });
  const pending = saved.scope === scope ? saved.models.filter((handoff) => {
    const endpoint = liveEndpoints.find((candidate) => candidate.id === handoff.endpointId);
    const model = endpoint?.models.find((candidate) => candidate.modelId === handoff.model.modelId);
    return !endpoint?.revokedAt && model?.loadOptions && model.gatewayAlias === handoff.previousAlias
      && (aliases.includes(handoff.previousAlias) || aliases.includes(handoff.model.gatewayAlias));
  }) : [];
  if (saved.scope !== scope || pending.length !== saved.models.length) setSaved({ scope, models: pending });
  /** Apply the pending model facts only to rows still carrying the superseded alias. */
  function reconcile(rows: readonly ModelEndpoint[]) {
    return pending.length ? rows.map((endpoint) => endpoint.revokedAt ? endpoint : ({
      ...endpoint,
      models: endpoint.models.map((model) => pending.find((handoff) =>
        model.loadOptions && handoff.endpointId === endpoint.id && handoff.model.modelId === model.modelId
          && model.gatewayAlias === handoff.previousAlias)?.model ?? model),
    })) : rows;
  }

  /** Update an alias replacement's facts while retaining its original feed alias. */
  function remember(endpoint: ModelEndpoint, previous: EndpointModel) {
    const model = endpoint.models.find((candidate) => candidate.modelId === previous.modelId);
    if (endpoint.revokedAt || !model?.loadOptions) return;
    setSaved((current) => {
      const models = current.scope === scope ? current.models : [];
      const pending = models.find((handoff) => handoff.endpointId === endpoint.id
        && handoff.model.modelId === model.modelId && handoff.model.gatewayAlias === previous.gatewayAlias);
      if (model.gatewayAlias === previous.gatewayAlias && !pending) return current;
      return {
        scope,
        models: [
          ...models.filter((handoff) => handoff.endpointId !== endpoint.id || handoff.model.modelId !== model.modelId),
          { endpointId: endpoint.id, previousAlias: pending?.previousAlias ?? previous.gatewayAlias, model },
        ],
      };
    });
  }
  return { endpoints: reconcile(liveEndpoints), remember, reconcile };
}
