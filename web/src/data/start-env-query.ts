import { queryOptions } from "@tanstack/react-query";

import { fetchStartEnv } from "./start-env-client";

/** The one read of a version's start.sh setup, shared by every page that offers it. */
export function startEnvQuery(taskId: string, userId: string) {
  return queryOptions({
    queryKey: ["start-env", userId, taskId], queryFn: ({ signal }) => fetchStartEnv(taskId, signal), retry: false,
  });
}
