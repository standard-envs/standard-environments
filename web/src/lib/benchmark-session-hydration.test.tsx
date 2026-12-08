import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import AppLayout from "@/app/(app)/layout";

vi.mock("@/lib/auth-config", () => ({ workosEnabled: () => false }));
vi.mock("@/lib/auth-session", () => ({ authenticatedIdentity: async () => null }));
vi.mock("@/components/read-intent-prefetch", () => ({ ReadIntentPrefetch: () => null }));
vi.mock("@/components/app-shell", () => ({ AppShell: ({ children }: { children: ReactNode }) => <>{children}</> }));
vi.mock("@/lib/live-events", () => ({ LiveEventsProvider: ({ children }: { children: ReactNode }) => <>{children}</> }));
vi.mock("@/lib/viewer-cache", () => ({ ViewerQueryClient: ({ children }: { children: ReactNode }) => <>{children}</> }));
vi.mock("@/lib/zero-reads", () => ({ ZeroReadProvider: ({ children }: { children: ReactNode }) => <>{children}</>, useZeroListChange: () => undefined }));

afterEach(() => { cleanup(); vi.unstubAllGlobals(); localStorage.clear(); });

it("announces the saved development identity, not the server default", async () => {
  localStorage.setItem("ge.dev-identity", JSON.stringify({
    userId: "dev-admin", role: "admin", displayName: "Dev Admin", canReview: true,
  }));
  const messages: unknown[] = [];
  vi.stubGlobal("BroadcastChannel", class {
    onmessage?: (event: { data: unknown }) => void;
    postMessage(value: unknown) { messages.push(value); }
    close() {}
  });
  const client = new QueryClient();
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <p>Dev page</p> })}</QueryClientProvider>);
  expect(screen.getByText("Dev page")).toBeVisible();
  await waitFor(() => expect(messages).toContainEqual({
    scope: JSON.stringify(["dev-admin", "admin", true]), identity: true,
  }));
  expect(messages).not.toContainEqual({
    scope: JSON.stringify(["dev-contributor", "contributor", false]), identity: true,
  });
  client.clear();
});
