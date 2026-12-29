"use client";

import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { useLayoutEffect, useState, type ReactNode } from "react";

import { viewerScope } from "./early-mint";
import { useIdentity } from "./identity";
import { createQueryClient } from "./query-client";
import { useClearWorkflowScope } from "./workflow-scope-url";

/** Viewer-scoped query clients retired when `ViewerQueryClient` replaced the signed-in scope. */
const RETIRED_VIEWER_CLIENTS = new WeakSet<QueryClient>();

/** Whether *client* belonged to a retired viewer scope that has since switched or unmounted. */
export function isViewerClientRetired(client: QueryClient): boolean {
  return RETIRED_VIEWER_CLIENTS.has(client);
}

/** One identity's cache; the key on this component replaces it when the scope changes. */
function ScopedQueryClient({ children }: { children: ReactNode }) {
  const [client] = useState(createQueryClient);
  useLayoutEffect(() => {
    RETIRED_VIEWER_CLIENTS.delete(client);
    return () => {
      RETIRED_VIEWER_CLIENTS.add(client);
    };
  }, [client]);
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

/** Keep the app's query cache inside the signed-in identity's lifetime: a changed
 *  identity mounts empty, while a same-identity rerender keeps every cached read. */
export function ViewerQueryClient({ children }: { children: ReactNode }) {
  const { identity } = useIdentity();
  const scope = viewerScope(identity);
  useClearWorkflowScope(scope);
  return (
    <ScopedQueryClient key={scope}>
      {children}
    </ScopedQueryClient>
  );
}
