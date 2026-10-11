import { useMutation } from "@tanstack/react-query";
import { useRef } from "react";

import { rerunRunGroup } from "@/data/run-groups-client";

/** Run again for a group: a retry of one click keeps that group's key, so the server
 * dedupes it; a landed rerun mints a new one, so a new click is a new run. */
export function useRunAgain(onLanded: () => Promise<unknown>) {
  // Per group: a click on another group must not cost an unsettled one its key.
  const keys = useRef(new Map<string, string>());
  return useMutation({
    mutationFn: (groupId: string) => {
      const key = keys.current.get(groupId) ?? `rerun:${groupId}:${crypto.randomUUID()}`;
      keys.current.set(groupId, key);
      return rerunRunGroup(groupId, key);
    },
    onSuccess: async (_group, groupId) => {
      keys.current.delete(groupId);
      await onLanded();
    },
  });
}
