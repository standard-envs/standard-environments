import { useMutation } from "@tanstack/react-query";

import { rerunRunGroup } from "@/data/run-groups-client";

/** The key each unsettled rerun was sent under, by what it reruns: a comparison for a
 * sibling, else the group. Shared by every row, since a comparison has a row per sibling. */
const keys = new Map<string, string>();

/** Run again for a group: a retry keeps its key, from any sibling's row, so the server
 * dedupes it; a landed rerun mints a new one, so a new click is a new run. */
export function useRunAgain(onLanded: () => Promise<unknown>) {
  return useMutation({
    mutationFn: (group: { readonly groupId: string; readonly comparisonId: string | null }) => {
      const scope = group.comparisonId ?? group.groupId;
      const key = keys.get(scope) ?? `rerun:${scope}:${crypto.randomUUID()}`;
      keys.set(scope, key);
      return rerunRunGroup(group.groupId, key);
    },
    onSuccess: async (_landed, group) => {
      keys.delete(group.comparisonId ?? group.groupId);
      await onLanded();
    },
  });
}
