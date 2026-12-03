"use client";

import { hashKey, type QueryClient, useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";

import { useBenchmarkQuery } from "@/lib/benchmark-cache/provider";

const zeroServedByClient = new WeakMap<QueryClient, Map<string, number>>();
let nextZeroServedEpoch = 0;

/** Track query-key epochs that received live Zero data for *client* without clearing shared caches. */
function zeroServedEpochs(client: QueryClient): Map<string, number> {
  let epochs = zeroServedByClient.get(client);
  if (!epochs) {
    epochs = new Map();
    zeroServedByClient.set(client, epochs);
  }
  return epochs;
}

/** Run the REST fallback query for a Zero-backed dataset hook, refreshing once after live or incomplete Zero data. */
export function useDatasetRestFallback<T>(options: {
  queryKey: readonly unknown[];
  queryFn: (signal: AbortSignal) => Promise<T>;
  restEnabled: boolean;
  zeroAnswer: unknown;
}) {
  const { queryKey, queryFn, restEnabled, zeroAnswer } = options;
  const keyHash = hashKey(queryKey);
  const client = useQueryClient();
  const served = zeroServedEpochs(client);
  useEffect(/** Record each Zero answer epoch and cancel any in-flight REST fallback once live Zero answers. */ () => {
    if (zeroAnswer === undefined) return;
    served.set(keyHash, ++nextZeroServedEpoch);
    if (!restEnabled) {
      void client.cancelQueries({
        predicate: /** Match this exact dataset query key. */ (item) => item.queryHash === keyHash,
      });
    }
  }, [client, served, keyHash, restEnabled, zeroAnswer]);
  const refetchAfterZero = restEnabled && (served.has(keyHash) || zeroAnswer !== undefined);
  const query = useBenchmarkQuery({
    queryKey,
    queryFn: /** Fetch REST and clear the Zero epoch only when no newer Zero answer arrived while in flight. */ async ({
      signal,
    }) => {
      const epochAtStart = served.get(keyHash);
      const result = await queryFn(signal);
      if (!signal.aborted && epochAtStart !== undefined && served.get(keyHash) === epochAtStart) {
        served.delete(keyHash);
      }
      return result;
    },
    enabled: restEnabled,
    ...(refetchAfterZero ? { staleTime: 0 } : {}),
  });
  useEffect(/** Trigger one fresh REST read after an idle or superseded fetch settles with an unconsumed Zero epoch. */ () => {
    if (restEnabled && query.fetchStatus === "idle" && !query.isError && served.has(keyHash)) {
      void client.refetchQueries(
        {
          type: "active",
          predicate: /** Match this exact dataset query key. */ (item) => item.queryHash === keyHash,
        },
        { cancelRefetch: false },
      );
    }
  }, [client, served, keyHash, restEnabled, zeroAnswer, query.fetchStatus, query.dataUpdatedAt, query.isError]);
  return query;
}
