"use client";

import { QueryClientProvider } from "@tanstack/react-query";
import { useState, type ReactNode } from "react";

import type { Identity } from "@/contracts";

import { useIdentity } from "./identity";
import { createQueryClient } from "./query-client";

/** The identity fields that decide which rows a cached read may show. */
function viewerCacheScope(identity: Identity): string {
  return JSON.stringify([identity.userId, identity.role, identity.canReview]);
}

/** One identity's cache; the key on this component replaces it when the scope changes. */
function ScopedQueryClient({ children }: { children: ReactNode }) {
  const [client] = useState(createQueryClient);
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

/**
 * Keep the app's query cache inside the signed-in identity's lifetime.
 *
 * A changed identity mounts a new client with an empty cache, so no hook can
 * read a row the previous viewer fetched. A same-identity rerender, including a
 * refreshed token or name, keeps the client and every cached read. The app
 * layout places this above `BenchmarkCacheProvider`, so page reads and the
 * benchmark browser cache always use the same client.
 */
export function ViewerQueryClient({ children }: { children: ReactNode }) {
  const { identity } = useIdentity();
  const scope = viewerCacheScope(identity);
  return (
    <ScopedQueryClient key={scope}>
      {children}
    </ScopedQueryClient>
  );
}
