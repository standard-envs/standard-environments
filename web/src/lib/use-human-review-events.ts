"use client";

import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { humanReviewKeys } from "@/data/human-reviews-client";
import { useIdentity } from "@/lib/identity";
import { useZeroReadClient, zeroReadQueries } from "@/lib/zero-reads";

/** Invalidate a group's batched review read on authorized metadata events, without polling. */
export function useHumanReviewEvents(groupId: string, enabled: boolean): boolean {
  const zero = useZeroReadClient();
  const { identity } = useIdentity();
  const client = useQueryClient();
  const scope = `${identity.userId}:${groupId}`;
  const [revokedScope, setRevokedScope] = useState<string>();
  useEffect(() => {
    if (!zero || !enabled) return;
    let active = true;
    let seen = false;
    let revision: number | undefined;
    const prefix = humanReviewKeys.group(identity.userId, groupId);
    const view = zero.materialize(zeroReadQueries.runGroups.reviewEvents({ groupId }), { ttl: 60 });
    const unsubscribe = view.addListener((value, resultType) => {
      if (!active) return;
      if (!value) {
        if (seen && resultType === "complete") {
          setRevokedScope(scope);
          void client.cancelQueries({ queryKey: prefix });
          client.removeQueries({ queryKey: prefix });
        }
        return;
      }
      if (value.groupId !== groupId) return;
      seen = true;
      setRevokedScope((previous) => previous === scope ? undefined : previous);
      if (revision !== value.revision) {
        revision = value.revision;
        void client.invalidateQueries({ queryKey: prefix });
      }
    });
    return () => { active = false; unsubscribe(); view.destroy(); };
  }, [zero, enabled, identity.userId, groupId, scope, client]);
  return revokedScope === scope;
}
