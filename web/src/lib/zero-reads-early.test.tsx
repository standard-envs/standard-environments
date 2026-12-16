import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { EARLY_MINT_SCRIPT, viewerScope } from "./early-mint";
import { useZeroNoClientReason } from "./zero-connection";
import { ZeroReadProvider, useZeroReadClient } from "./zero-reads";
import { resetSync, sync, syncJwt } from "./zero-reads.test-support";

const VIEWER = { userId: "alice", role: "contributor", canReview: false, email: "alice@example.test" } as const;
const mode = vi.hoisted(() => ({ isDevelopment: false }));
vi.mock("@/lib/identity", () => ({ useIdentity: /** A verified hosted viewer, or the local switcher's in development. */ () => ({ identity: VIEWER, isDevelopment: mode.isDevelopment }) }));
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => (await import("./zero-reads.test-support")).queriesModule);
vi.mock("@rocicorp/zero", async () => (await import("./zero-reads.test-support")).zeroModule);

/** Same-name channels deliver each other's messages on a later task. */
class TestChannel {
  static open: TestChannel[] = [];
  onmessage: ((event: { data: unknown }) => void) | null = null;
  /** Join the named channel. */
  constructor(readonly name: string) { TestChannel.open.push(this); }
  /** Deliver to every other open channel of this name. */
  postMessage(data: unknown) { for (const other of TestChannel.open) if (other !== this) setTimeout(() => other.onmessage?.({ data })); }
  /** Leave the channel. */
  close() { TestChannel.open = TestChannel.open.filter((each) => each !== this); }
}

/** Each POST the page makes, held until the test answers it. */
let posts: { resolve: (response: Response) => void }[] = [];

/** Show why the provider has no client, or that one is mounted. */
function ClientProbe() {
  const client = useZeroReadClient();
  const reason = useZeroNoClientReason();
  return <span data-testid="client">{client ? "mounted" : reason ?? "starting"}</span>;
}

/** Run the layout's exact static body for this viewer, as the parser would. */
function runScript() {
  const element = document.createElement("script");
  element.setAttribute("data-scope", viewerScope(VIEWER));
  Object.defineProperty(document, "currentScript", { configurable: true, value: element });
  new Function(EARLY_MINT_SCRIPT)();
  Object.defineProperty(document, "currentScript", { configurable: true, value: null });
}

/** A mint answer in the API's shape for this viewer, with *over* replacing fields. */
const answer = (over: object = {}) => Response.json({
  token: "early-jwt", expires_at: Math.floor(Date.now() / 1000) + 300, user_id: "alice", role: "contributor", can_review: false,
  permissions_generation: 3, api_key_prefix: "ge-sk-", ...over,
});

/** Mount the provider under Strict Mode and let its deferred start run. */
async function mount() {
  render(<StrictMode><ZeroReadProvider><ClientProbe /></ZeroReadProvider></StrictMode>);
  await act(async () => {});
}

beforeEach(() => {
  posts = [];
  TestChannel.open = [];
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("BroadcastChannel", TestChannel);
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => posts.push({ resolve }))));
});
afterEach(() => {
  mode.isDevelopment = false;
  cleanup();
  delete (document as unknown as { __geEarlyMint?: unknown }).__geEarlyMint;
  resetSync();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

it("takes the document's pending mint under Strict Mode: no second POST and no client until it lands", async () => {
  runScript();
  await mount();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(sync.options).toHaveLength(0);
  posts[0].resolve(answer());
  await waitFor(() => expect(screen.getByTestId("client")).toHaveTextContent("mounted"));
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(sync.options).toHaveLength(1);
  expect(sync.options[0]).toMatchObject({ auth: "early-jwt", userID: "alice" });
  expect(sync.queries.filter((query) => JSON.stringify(query).includes("viewer"))).toHaveLength(1);
});

it("connects with the document's token, and renews 240 s after its request, when the page's clock runs ahead of the server's", async () => {
  const timers = vi.spyOn(globalThis, "setTimeout");
  runScript();
  await mount();
  // The server's clock is 330 s behind this page's, so its five-minute expiry already reads as past here.
  posts[0].resolve(answer({ expires_at: Math.floor(Date.now() / 1000) - 30 }));
  await waitFor(() => expect(screen.getByTestId("client")).toHaveTextContent("mounted"));
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(sync.options[0]).toMatchObject({ auth: "early-jwt" });
  const renewals = timers.mock.calls.map((call) => call[1]).filter((delay): delay is number => typeof delay === "number" && delay > 200_000 && delay <= 240_000);
  expect(renewals).toHaveLength(1);
});

it.each([["user_id", "mallory"], ["role", "admin"], ["can_review", true]])("builds no client when the server's %s names another viewer, and tells the session", async (field, value) => {
  const changed = vi.fn();
  window.addEventListener("ge-account-changed", changed);
  try {
    runScript();
    await mount();
    posts[0].resolve(answer({ [field]: value }));
    await waitFor(() => expect(changed).toHaveBeenCalledTimes(1));
    expect(sync.options).toHaveLength(0);
    expect(fetch).toHaveBeenCalledTimes(1);
  } finally {
    window.removeEventListener("ge-account-changed", changed);
  }
});

it("starts nothing when another account was announced before it mounted", async () => {
  runScript();
  const tab = new TestChannel("ge-benchmark-cache-v1");
  tab.postMessage({ scope: viewerScope({ userId: "bob", role: "contributor", canReview: false }), identity: true });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve)); });
  await mount();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(sync.options).toHaveLength(0);
  expect(screen.getByTestId("client")).toHaveTextContent("starting");
});

it("connects in development, where the dev API's fixture need not match the switched identity", async () => {
  mode.isDevelopment = true;
  const changed = vi.fn();
  window.addEventListener("ge-account-changed", changed);
  try {
    await mount();
    // The page toggled review locally; X-Dev-User carries only the id, so the fixture still answers its own grant.
    posts[0].resolve(answer({ token: "dev-jwt", can_review: true }));
    await waitFor(() => expect(screen.getByTestId("client")).toHaveTextContent("mounted"));
    expect(sync.options[0]).toMatchObject({ auth: "dev-jwt" });
    expect(changed).not.toHaveBeenCalled();
  } finally {
    window.removeEventListener("ge-account-changed", changed);
  }
});

it("replaces an answer from an API older than the scope fields with one ordinary mint", async () => {
  runScript();
  await mount();
  posts[0].resolve(Response.json({ token: "legacy-jwt", expires_at: Math.floor(Date.now() / 1000) + 300 }));
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  posts[1].resolve(answer({ token: "fresh-jwt" }));
  await waitFor(() => expect(screen.getByTestId("client")).toHaveTextContent("mounted"));
  expect(sync.options[0]).toMatchObject({ auth: "fresh-jwt" });
});

/** An older API's answer: a token and no scope fields. */
const legacy = (token: string) => Response.json({ token, expires_at: Math.floor(Date.now() / 1000) + 300, permissions_generation: 3 });

it("builds no client when an older API's token names another account, and tells the session", async () => {
  const changed = vi.fn();
  window.addEventListener("ge-account-changed", changed);
  try {
    await mount();
    posts[0].resolve(legacy(syncJwt("legacy-jwt", "mallory")));
    await waitFor(() => expect(changed).toHaveBeenCalledTimes(1));
    expect(sync.options).toHaveLength(0);
  } finally {
    window.removeEventListener("ge-account-changed", changed);
  }
});

it("builds no client and blocks nothing when an older API's token names no readable account", async () => {
  const changed = vi.fn();
  window.addEventListener("ge-account-changed", changed);
  try {
    await mount();
    posts[0].resolve(legacy("legacy-jwt"));
    await waitFor(() => expect(screen.getByTestId("client")).toHaveTextContent("mint-failed"));
    expect(sync.options).toHaveLength(0);
    expect(changed).not.toHaveBeenCalled();
  } finally {
    window.removeEventListener("ge-account-changed", changed);
  }
});

it("holds the ordinary mint that replaces an older API's early answer to its token's account", async () => {
  const changed = vi.fn();
  window.addEventListener("ge-account-changed", changed);
  try {
    runScript();
    await mount();
    posts[0].resolve(legacy(syncJwt("early-jwt", "alice")));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    posts[1].resolve(legacy(syncJwt("fresh-jwt", "mallory")));
    await waitFor(() => expect(changed).toHaveBeenCalledTimes(1));
    expect(sync.options).toHaveLength(0);
  } finally {
    window.removeEventListener("ge-account-changed", changed);
  }
});

it("replaces an answer whose request started 240 s before the provider took it with one ordinary mint", async () => {
  runScript();
  posts[0].resolve(answer());
  await act(async () => { await new Promise((resolve) => setTimeout(resolve)); });
  vi.spyOn(performance, "now").mockReturnValue(performance.now() + 240_000);
  await mount();
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  posts[1].resolve(answer({ token: "fresh-jwt" }));
  await waitFor(() => expect(screen.getByTestId("client")).toHaveTextContent("mounted"));
  expect(sync.options[0]).toMatchObject({ auth: "fresh-jwt" });
});

it("reports a refused early mint as mint-failed, with no immediate second POST", async () => {
  runScript();
  await mount();
  posts[0].resolve(new Response(null, { status: 401 }));
  await waitFor(() => expect(screen.getByTestId("client")).toHaveTextContent("mint-failed"));
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(sync.options).toHaveLength(0);
});

it("refuses an answer that names only part of its scope", async () => {
  runScript();
  await mount();
  posts[0].resolve(answer({ role: undefined }));
  await waitFor(() => expect(screen.getByTestId("client")).toHaveTextContent("mint-failed"));
  expect(sync.options).toHaveLength(0);
});

it("waits for a prerendered page to be shown before it mints", async () => {
  Object.defineProperty(document, "prerendering", { configurable: true, value: true });
  try {
    await mount();
    expect(fetch).not.toHaveBeenCalled();
  } finally {
    delete (document as unknown as { prerendering?: boolean }).prerendering;
  }
  await act(async () => { document.dispatchEvent(new Event("prerenderingchange")); });
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("drops a claimed mint still in flight at pagehide, and mints once when the page comes back from the back/forward cache", async () => {
  runScript();
  await mount();
  await act(async () => { window.dispatchEvent(new Event("pagehide")); });
  const restored = new Event("pageshow");
  Object.defineProperty(restored, "persisted", { value: true });
  await act(async () => { window.dispatchEvent(restored); });
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  posts[1].resolve(answer({ token: "restored-jwt" }));
  await waitFor(() => expect(screen.getByTestId("client")).toHaveTextContent("mounted"));
  posts[0].resolve(answer());
  await act(async () => { await new Promise((resolve) => setTimeout(resolve)); });
  expect(sync.options).toHaveLength(1);
  expect(sync.options[0]).toMatchObject({ auth: "restored-jwt" });
});

it("mints for itself when the document ran no script", async () => {
  await mount();
  expect(fetch).toHaveBeenCalledTimes(1);
  posts[0].resolve(answer({ token: "ordinary-jwt" }));
  await waitFor(() => expect(screen.getByTestId("client")).toHaveTextContent("mounted"));
  expect(sync.options[0]).toMatchObject({ auth: "ordinary-jwt" });
});
