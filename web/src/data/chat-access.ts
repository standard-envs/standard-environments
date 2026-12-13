import { useQuery } from "@tanstack/react-query";

import { fetchAnalysisLaunchOptions, pluginLaunchOptionsKey } from "@/data/analyses-client";
import { DatasetRequestError } from "@/data/dataset-client";
import { hasSavedConversations } from "@/data/task-qa-client";
import { useIdentity } from "@/lib/identity";

/** What a chat plugin's entry points show the caller. */
export interface ChatAccess {
  /** The answer has arrived; until then nothing is shown and nothing is refused. */
  readonly known: boolean;
  /** The switch lets the caller in, or they have conversations to read; false until known. */
  readonly shown: boolean;
  /** The plugin is open to everyone and the caller has not saved a pick of their own. */
  readonly needsPick: boolean;
  /** The switch keeps the caller out: their saved conversations show, nothing new starts. */
  readonly closed: boolean;
  /** The answer could not be read, so the entry point says so instead of staying empty. */
  readonly failed: boolean;
  /** The switch itself keeps the caller out, whatever they saved; false until it answers. */
  readonly keptOut: boolean;
}

/** What *plugin*'s entry point shows the caller, in one workspace (a benchmark's, or none): the
 *  switch and their picks gate starting, and their own saved conversations stay readable. */
export function useChatAccess(plugin: string, benchmarkId?: string): ChatAccess {
  const { identity } = useIdentity();
  const options = useQuery({
    queryKey: pluginLaunchOptionsKey(identity.userId, identity.role, plugin),
    queryFn: ({ signal }) => fetchAnalysisLaunchOptions(signal, plugin, true),
    staleTime: 60_000,
  });
  const refusal = options.data?.refusal ?? null;
  const keptOut = options.isSuccess && (refusal === "off" || refusal === "admins_only");
  // Asked only of a caller the switch keeps out: what they saved earlier is still theirs to read.
  const saved = useQuery({
    queryKey: ["chat-saved-conversations", identity.userId, plugin, benchmarkId ?? null],
    queryFn: ({ signal }) => hasSavedConversations(signal, plugin, benchmarkId),
    enabled: keptOut,
    staleTime: 60_000,
  });
  const closed = keptOut && saved.data === true;
  // A 404 is the API's `unknown_plugin`: no such plugin ships here, an answer that hides the entry point.
  // Review note: the status alone names it, since `launch_options` 404s only through `load`'s
  // `unknown_plugin` (`plugin_runs.py`); `target_missing` comes from the launch paths, not this read.
  const absent = (options.isSuccess && options.data === null) ||
    (options.error instanceof DatasetRequestError && options.error.status === 404);
  return {
    known: absent || (options.isSuccess && (!keptOut || saved.isSuccess)),
    shown: options.isSuccess && !absent && (!keptOut || closed),
    needsPick: refusal === "not_picked",
    closed,
    failed: (options.isError && !absent) || (keptOut && saved.isError),
    keptOut,
  };
}
