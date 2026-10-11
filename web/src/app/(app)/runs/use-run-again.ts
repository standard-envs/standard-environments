import { useMutation } from "@tanstack/react-query";
import { useRef } from "react";

import { rerunRunGroup } from "@/data/run-groups-client";

/** Run again for a group: a retry of one click keeps its key, so the server dedupes it;
 * a landed rerun or another group mints a new one, so a new click is a new round. */
export function useRunAgain(onLanded: () => Promise<unknown>) {
  const held = useRef<{ readonly groupId: string; readonly key: string } | undefined>(undefined);
  return useMutation({
    mutationFn: (groupId: string) => {
      if (held.current?.groupId !== groupId) {
        held.current = { groupId, key: `rerun:${groupId}:${crypto.randomUUID()}` };
      }
      return rerunRunGroup(groupId, held.current.key);
    },
    onSuccess: async () => {
      held.current = undefined;
      await onLanded();
    },
  });
}
