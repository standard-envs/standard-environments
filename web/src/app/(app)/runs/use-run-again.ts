import { useMutation } from "@tanstack/react-query";

import { rerunRunGroup } from "@/data/run-groups-client";

/** The key each unsettled rerun was sent under, by what it reruns: a comparison for a
 * sibling, else the group. Shared by every row, since a comparison has a row per sibling. */
const keys = new Map<string, string>();

type Rerun = { readonly groupId: string; readonly comparisonId: string | null };

/** Run again for a group: a retry keeps its key, from any sibling's row, so the server
 * dedupes it; a landed rerun mints a new one, so a new click is a new run. */
export function useRunAgain(onLanded: () => Promise<unknown>) {
  return useMutation({
    // The key is fixed as the request starts, so its landing clears that key and no newer one.
    onMutate: (group: Rerun) => {
      const scope = group.comparisonId ?? group.groupId;
      const key = keys.get(scope) ?? `rerun:${scope}:${crypto.randomUUID()}`;
      keys.set(scope, key);
      return { scope, key };
    },
    mutationFn: (group: Rerun) => {
      const scope = group.comparisonId ?? group.groupId;
      return rerunRunGroup(group.groupId, keys.get(scope) ?? `rerun:${scope}:${crypto.randomUUID()}`);
    },
    onSuccess: async (_landed, _group, sent) => {
      if (sent && keys.get(sent.scope) === sent.key) keys.delete(sent.scope);
      await onLanded();
    },
  });
}
