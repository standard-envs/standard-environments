import { useMutation } from "@tanstack/react-query";

import { rerunRunGroup } from "@/data/run-groups-client";

/** The key each unsettled rerun was sent under, by what it reruns: a comparison for a
 * sibling, else the group. Shared by every row, since a comparison has a row per sibling. */
const keys = new Map<string, string>();

type Rerun = { readonly groupId: string; readonly comparisonId: string | null };
type Sent = { readonly groupId: string; readonly scope: string; readonly key: string };

/** One rerun request, its key fixed here and nowhere else: the scope's unsettled key, so a
 * retry from any sibling's row is deduped by the server, or a new one. */
function keyed(group: Rerun): Sent {
  const scope = group.comparisonId ?? group.groupId;
  const key = keys.get(scope) ?? `rerun:${scope}:${crypto.randomUUID()}`;
  keys.set(scope, key);
  return { groupId: group.groupId, scope, key };
}

/** Run again for a group. A landed rerun clears the key it was sent under and no newer
 * one, so the next click is a new run and a late landing never costs a retry its key. */
export function useRunAgain(onLanded: () => Promise<unknown>) {
  const mutation = useMutation({
    mutationFn: (sent: Sent) => rerunRunGroup(sent.groupId, sent.key),
    onSuccess: async (_landed, sent) => {
      if (keys.get(sent.scope) === sent.key) keys.delete(sent.scope);
      await onLanded();
    },
  });
  return {
    ...mutation,
    mutate: (group: Rerun) => mutation.mutate(keyed(group)),
    mutateAsync: (group: Rerun) => mutation.mutateAsync(keyed(group)),
  };
}
