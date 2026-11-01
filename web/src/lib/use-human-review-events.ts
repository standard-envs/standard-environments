"use client";

import { useEffect } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { humanReviewKeys } from "@/data/human-reviews-client";
import { useIdentity } from "@/lib/identity";
import { useZeroReadClient, zeroReadQueries } from "@/lib/zero-reads";

/** Invalidate a group's batched review read on authorized metadata events, without polling. */
export function useHumanReviewEvents(groupId: string, enabled: boolean): void {
  const zero = useZeroReadClient();
  const { identity } = useIdentity();
  const client = useQueryClient();
  useEffect(() => {
    if (!zero || !enabled) return;
    let active = true;
    let revision: number | undefined;
    const prefix = humanReviewKeys.group(identity.userId, groupId);
    const view = zero.materialize(zeroReadQueries.runGroups.reviewEvents({ groupId }), { ttl: 60 });
    const unsubscribe = view.addListener((value) => {
      if (!active || !value || value.groupId !== groupId || revision === value.revision) return;
      revision = value.revision;
      void client.invalidateQueries({ queryKey: prefix });
    });
    return () => { active = false; unsubscribe(); view.destroy(); };
  }, [zero, enabled, identity.userId, groupId, client]);
}
