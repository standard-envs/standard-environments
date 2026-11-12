import { useQuery } from "@tanstack/react-query";

import { fetchAnalysisLaunchOptions, pluginLaunchOptionsKey } from "@/data/analyses-client";
import { useIdentity } from "@/lib/identity";

/** What a chat plugin's entry points show the caller. */
export interface ChatAccess {
  /** The answer has arrived; until then nothing is shown and nothing is refused. */
  readonly known: boolean;
  /** The plugin's launch switch lets the caller in; false until the answer arrives. */
  readonly shown: boolean;
  /** The plugin is open to everyone and the caller has not saved a pick of their own. */
  readonly needsPick: boolean;
  /** The answer could not be read, so the entry point says so instead of staying empty. */
  readonly failed: boolean;
}

/** Whether the caller may chat with *plugin*, from its launch switch and their picks:
 *  hidden when it is off or limited to admins, and asked for a pick when they have none. */
export function useChatAccess(plugin: string): ChatAccess {
  const { identity } = useIdentity();
  const options = useQuery({
    queryKey: pluginLaunchOptionsKey(identity.userId, identity.role, plugin),
    queryFn: ({ signal }) => fetchAnalysisLaunchOptions(signal, plugin),
    staleTime: 60_000,
  });
  const refusal = options.data?.refusal ?? null;
  return {
    known: options.isSuccess,
    shown: options.isSuccess && refusal !== "off" && refusal !== "admins_only",
    needsPick: refusal === "not_picked",
    failed: options.isError,
  };
}
