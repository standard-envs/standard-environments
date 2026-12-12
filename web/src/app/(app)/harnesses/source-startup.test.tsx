import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useZeroReadStarting } from "@/lib/zero-connection";
import { ZeroReadProvider } from "@/lib/zero-reads";
import { appears } from "@/test/events";
import { holdRequests } from "@/test/held-requests";
import { HarnessSource } from "./source";

// The real provider and catalog hook over a replica that answers the stored catalog rows it is given.
const sync = vi.hoisted(/** The replica's connection state and stored rows. */ () => ({ rows: [] as unknown[] }));
vi.mock("@/lib/identity", /** One signed-in reader. */ () => ({ useIdentity: /** Return the reader. */ () => ({ identity: { userId: "alice" } }) }));
vi.mock("../../../../../services/zero/src/schema", /** No schema is read by the fake replica. */ () => ({ schema: {} }));
vi.mock("../../../../../services/zero/src/queries", /** The catalog query the hook opens. */ () => ({ queries: { harnesses: { catalog: vi.fn(() => ({})) } } }));
vi.mock("@rocicorp/zero", /** A connected replica holding `sync.rows`. */ () => ({
  Zero: class {
    connection = { connect: vi.fn(), state: { current: { name: "connected" }, subscribe: /** No later state changes. */ () => () => undefined } };
    /** Answer every catalog view at once with the stored rows, complete. */
    materialize() { return { addListener: /** Deliver the stored rows. */ (listener: (rows: unknown[], type: string) => void) => { listener(sync.rows, "complete"); return vi.fn(); }, destroy: vi.fn() }; }
    /** Release the replica. */
    close() { return Promise.resolve(); }
  },
}));

const NO_ORIGINAL = "Original implementation source is not available here.";
const ROW = { id: "claude-code", position: 0, item: { id: "claude-code", name: "Claude Code", origin: "harbor_native", status: "validated" }, originalUnavailable: NO_ORIGINAL, adapterUnavailable: null };
const ADAPTER_TREE = { kind: "harbor", repository: "Installed Harbor source", revision: "sha256:abc", paths: ["adapter.py"], sizes: { "adapter.py": 18 }, entrypoints: ["adapter.py"], view: "adapter" };

beforeEach(/** A build with a replica, holding the stored catalog. */ () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  sync.rows = [ROW];
});
afterEach(/** Drop the build setting and the fetch stub. */ () => { vi.unstubAllEnvs(); vi.unstubAllGlobals(); });

/** Says whether the provider is still starting this reader's replica. */
function Startup() {
  return <p>{useZeroReadStarting() ? "starting" : "started"}</p>;
}

/** The app's providers around *children*, which a rerender swaps as a navigation does. */
function openApp(children: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The page under the real replica provider. */
  const app = (page: ReactNode) => <QueryClientProvider client={client}><ZeroReadProvider><Startup />{page}</ZeroReadProvider></QueryClientProvider>;
  const view = render(app(children));
  return { ...view, navigate: (page: ReactNode) => view.rerender(app(page)) };
}

/** Answer the adapter tree and its file, then the token, and wait for the confirmed adapter source. */
async function finishLoad(server: ReturnType<typeof holdRequests>, container: HTMLElement) {
  await server.answer("/tree?view=default", Response.json(ADAPTER_TREE));
  await server.answer("/file?view=adapter", new Response('print("adapter")\n'));
  expect(container.querySelector("code.harness-code")).toBeNull();
  await server.answer("/sync/token", Response.json({ token: "sync-jwt" }));
  await appears(/** The catalog arrives through the replica and confirms the adapter. */ () => container.querySelector("code.harness-code")?.textContent?.includes('print("adapter")'));
  expect(container.querySelector("code.harness-code")).toHaveTextContent('print("adapter")');
}

it("reads a bare address's default while the provider starts its replica, and adopts it from the replica's catalog", /** A hard load with the real provider. */ async () => {
  const server = holdRequests();
  const { container } = openApp(<HarnessSource name="claude-code" />);
  await server.sent(2); // The default read and the token mint both leave at mount.
  expect(server.urls).toHaveLength(2);
  expect(screen.getByText("starting")).toBeVisible();
  await finishLoad(server, container);
  expect(screen.getByText("started")).toBeVisible();
  expect([server.trees().length, server.files().length]).toEqual([1, 1]);
  expect(server.urls.some((url) => url.includes("view=original") || url.includes("/agents/catalog"))).toBe(false);
});

it("reads the default for a bare page opened before the replica has started", /** A click during startup is eligible too. */ async () => {
  const server = holdRequests();
  const app = openApp(null);
  await server.sent(1); // The token mint leaves at mount.
  expect(server.urls).toHaveLength(1);
  app.navigate(<HarnessSource name="claude-code" />);
  await server.sent(2); // The page's default read leaves before the replica starts.
  expect(server.trees()).toHaveLength(1);
  expect(server.trees()[0]).toMatch(/view=default$/);
  await finishLoad(server, app.container);
  expect([server.trees().length, server.files().length]).toEqual([1, 1]);
});

it("reads a bare page opened on a started replica as before, with no default read", /** A connected soft visit is unchanged. */ async () => {
  const server = holdRequests();
  const app = openApp(null);
  await server.answer("/sync/token", Response.json({ token: "sync-jwt" }));
  expect(await appears(() => screen.queryByText("started"))).toBeVisible();
  app.navigate(<HarnessSource name="claude-code" />);
  await server.answer("/tree?view=adapter", Response.json(ADAPTER_TREE));
  await server.answer("/file?view=adapter", new Response('print("adapter")\n'));
  await appears(/** The adapter source renders. */ () => app.container.querySelector("code.harness-code")?.textContent?.includes('print("adapter")'));
  expect(app.container.querySelector("code.harness-code")).toHaveTextContent('print("adapter")');
  expect(server.urls.some((url) => url.includes("view=default"))).toBe(false);
  expect([server.trees().length, server.files().length]).toEqual([1, 1]);
});
