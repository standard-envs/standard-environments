"use client";

import { useState } from "react";
import type { EndpointModel, ModelEndpoint } from "@/contracts";
import {
  emptyStudioAliasHandoffState,
  observeStudioAliasHandoff,
  reconcileStudioAliasHandoff,
  recordStudioAliasHandoff,
  type StudioAliasHandoffState,
} from "./studio-alias-handoff-machine";

/** Thin React wrapper over the pure Studio alias handoff state machine; holds no timers and resets on scope change. */
export function useStudioAliasHandoff(
  liveEndpoints: readonly ModelEndpoint[],
  aliases: readonly (string | undefined)[],
  scope: string,
) {
  const [saved, setSaved] = useState<StudioAliasHandoffState>(
    /** Initialize an idle handoff state for the starting scope. */ () => emptyStudioAliasHandoffState(scope),
  );
  const observed = observeStudioAliasHandoff(saved, liveEndpoints, aliases, scope);
  if (observed !== saved) setSaved(observed);

  /** Project *rows* with any active bridged model facts applied to superseded feed aliases. */
  function reconcile(rows: readonly ModelEndpoint[]) {
    return reconcileStudioAliasHandoff(observed, rows);
  }

  /** Record an authorized owner-detail response for *previous* in the current scope. */
  function remember(endpoint: ModelEndpoint, previous: EndpointModel) {
    setSaved(/** Advance the scope-bound state machine with the confirmed detail row. */ (current) => {
      const scoped = current.scope === scope ? current : emptyStudioAliasHandoffState(scope);
      return recordStudioAliasHandoff(scoped, endpoint, previous);
    });
  }

  return { endpoints: reconcile(liveEndpoints), remember, reconcile };
}
