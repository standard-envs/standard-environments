import { render, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { ZeroReadProvider } from "./zero-reads";

const sync = vi.hoisted(() => ({ userId: "alice", options: [] as Record<string, unknown>[], close: vi.fn(), connect: vi.fn() }));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: sync.userId } }) }));
vi.mock("../../../services/zero/src/schema", () => ({ schema: {} }));
vi.mock("../../../services/zero/src/queries", () => ({ queries: {} }));
vi.mock("@rocicorp/zero", () => ({
  Zero: class {
    connection = { connect: sync.connect };
    /** Record credentials and storage selected by the actual provider. */
    constructor(options: Record<string, unknown>) { sync.options.push(options); }
    /** Release the old user's in-memory replica. */
    close() { sync.close(); return Promise.resolve(); }
  },
}));

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); sync.options.length = 0; sync.close.mockClear(); sync.userId = "alice"; });

it("leaves sync disabled without the explicit URL flag", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  render(<ZeroReadProvider>REST content</ZeroReadProvider>);
  expect(fetch).not.toHaveBeenCalled();
  expect(sync.options).toHaveLength(0);
});

it("uses only a dedicated sync credential and closes the old identity's replica", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const fetch = vi.fn(async () => Response.json({ token: "narrow-sync-jwt", expires_at: 9999999999 }));
  vi.stubGlobal("fetch", fetch);
  const view = render(<ZeroReadProvider>REST content</ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  expect(fetch).toHaveBeenCalledWith("/api/ge/sync/token", expect.objectContaining({ method: "POST", cache: "no-store" }));
  expect(sync.options[0]).toMatchObject({ userID: "alice", context: { userId: "alice" }, auth: "narrow-sync-jwt", kvStore: "mem" });
  sync.userId = "bob";
  view.rerender(<ZeroReadProvider>REST content</ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(2));
  expect(sync.close).toHaveBeenCalledTimes(1);
  expect(sync.options[1]).toMatchObject({ userID: "bob", context: { userId: "bob" } });
  view.unmount();
  expect(sync.close).toHaveBeenCalledTimes(2);
});
