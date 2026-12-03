"use client";

import { hashKey, type QueryClient, useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";

import { useBenchmarkQuery } from "@/lib/benchmark-cache/provider";

type ZeroServedState = {
  epoch: number;
  failedEpoch?: number;
};

const zeroServedByClient = new WeakMap<QueryClient, Map<string, ZeroServedState>>();
let nextZeroServedEpoch = 0;

/** Track query-key epochs that received live Zero data for *client* without clearing shared caches. */
function zeroServedEpochs(client: QueryClient): Map<string, ZeroServedState> {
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
    served.set(keyHash, { epoch: ++nextZeroServedEpoch });
    if (!restEnabled) {
      void client.cancelQueries({
        predicate: /** Match this exact dataset query key. */ (item) => item.queryHash === keyHash,
      });
    }
  }, [client, served, keyHash, restEnabled, zeroAnswer]);
  const refetchAfterZero = restEnabled && (served.has(keyHash) || zeroAnswer !== undefined);
  const query = useBenchmarkQuery({
    queryKey,
    queryFn: /** Fetch REST, clearing the Zero epoch on success or marking it failed if no newer Zero answer arrived. */ async ({
      signal,
    }) => {
      const epochAtStart = served.get(keyHash)?.epoch;
      try {
        const result = await queryFn(signal);
        if (!signal.aborted && epochAtStart !== undefined && served.get(keyHash)?.epoch === epochAtStart) {
          served.delete(keyHash);
        }
        return result;
      } catch (error) {
        const current = served.get(keyHash);
        if (!signal.aborted && epochAtStart !== undefined && current?.epoch === epochAtStart) {
          current.failedEpoch = epochAtStart;
        }
        throw error;
      }
    },
    enabled: restEnabled,
    ...(refetchAfterZero ? { staleTime: 0 } : {}),
  });
  useEffect(/** Trigger one fresh REST read after an idle or superseded fetch settles with an unattempted Zero epoch. */ () => {
    const pending = served.get(keyHash);
    if (restEnabled && query.fetchStatus === "idle" && pending !== undefined && pending.failedEpoch !== pending.epoch) {
      void client.refetchQueries(
        {
          type: "active",
          predicate: /** Match this exact dataset query key. */ (item) => item.queryHash === keyHash,
        },
        { cancelRefetch: false },
      );
    }
  }, [client, served, keyHash, restEnabled, zeroAnswer, query.fetchStatus, query.dataUpdatedAt, query.errorUpdatedAt]);
  return query;
}
