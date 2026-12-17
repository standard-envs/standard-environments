import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { EARLY_MINT_SCRIPT, adoptEarlyMintChannel, announceAccountChange, cancelEarlyMint, earlyMintChanged, takeEarlyMint, viewerScope } from "./early-mint";

const SCOPE = viewerScope({ userId: "user-a", role: "contributor", canReview: false });
const OTHER = viewerScope({ userId: "user-b", role: "contributor", canReview: false });

/** Same-name channels deliver each other's messages on a later task, as browsers do. */
class TestChannel {
  static open: TestChannel[] = [];
  onmessage: ((event: { data: unknown }) => void) | null = null;
  /** Join the named channel. */
  constructor(readonly name: string) { TestChannel.open.push(this); }
  /** Deliver to every other open channel of this name. */
  postMessage(data: unknown) {
    for (const other of TestChannel.open) if (other !== this && other.name === this.name) setTimeout(() => other.onmessage?.({ data }));
  }
  /** Leave the channel. */
  close() { TestChannel.open = TestChannel.open.filter((each) => each !== this); }
}

/** A fetch whose answer the test settles, recording each call's URL, options and signal. */
function heldFetch() {
  const calls: { url: string; init: RequestInit; resolve: (response: unknown) => void; reject: (error: unknown) => void }[] = [];
  const fetcher = vi.fn((url: string, init: RequestInit) => new Promise((resolve, reject) => {
    calls.push({ url, init, resolve, reject });
    init.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
  }));
  vi.stubGlobal("fetch", fetcher);
  return { fetcher, calls };
}

/** Run the exact static body as the parser would, with *scope* on its element. */
function runScript(scope = SCOPE) {
  const element = document.createElement("script");
  element.setAttribute("data-scope", scope);
  Object.defineProperty(document, "currentScript", { configurable: true, value: element });
  new Function(EARLY_MINT_SCRIPT)();
  Object.defineProperty(document, "currentScript", { configurable: true, value: null });
}

/** Announce *scope* from another tab and let the message arrive. */
async function announce(data: object) {
  const tab = new TestChannel("ge-benchmark-cache-v1");
  tab.postMessage(data);
  tab.close();
  await vi.advanceTimersByTimeAsync(0);
}

const MINTED = { token: "sync-jwt", expires_at: 1_900_000_300, user_id: "user-a", role: "contributor", can_review: false, permissions_generation: 0 };

beforeEach(() => {
  vi.useFakeTimers();
  TestChannel.open = [];
  vi.stubGlobal("BroadcastChannel", TestChannel);
});
afterEach(() => {
  delete (document as unknown as { __geEarlyMint?: unknown }).__geEarlyMint;
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("the document's early mint", () => {
  it("starts one same-origin no-store POST however many times the static body runs", () => {
    const { fetcher, calls } = heldFetch();
    runScript();
    runScript();
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(calls[0].url).toBe("/api/ge/sync/token");
    expect(calls[0].init).toMatchObject({ method: "POST", cache: "no-store", credentials: "same-origin" });
    expect(calls[0].init.body).toBeUndefined();
    expect(calls[0].init.keepalive).toBeUndefined();
  });

  it("aborts, keeps no answer and marks the account changed when another account is announced", async () => {
    const { calls } = heldFetch();
    runScript();
    await announce({ scope: OTHER, identity: true });
    expect(calls[0].init.signal?.aborted).toBe(true);
    calls[0].resolve(Response.json(MINTED));
    await vi.advanceTimersByTimeAsync(0);
    expect(earlyMintChanged(SCOPE)).toBe(true);
    expect(takeEarlyMint(SCOPE)).toBe("changed");
  });

  it("answers changed only to the viewer it was rendered for", async () => {
    heldFetch();
    runScript();
    await announce({ scope: OTHER, identity: true });
    expect(takeEarlyMint(OTHER)).toBeUndefined();
    expect(takeEarlyMint(SCOPE)).toBe("changed");
  });

  it("treats a sign-out announcement as another account", async () => {
    const { calls } = heldFetch();
    runScript();
    await announce({ scope: "", identity: true, purge: true });
    expect(calls[0].init.signal?.aborted).toBe(true);
    expect(takeEarlyMint(SCOPE)).toBe("changed");
  });

  it("keeps running through this account's own announcements and other tabs' purges", async () => {
    const { calls } = heldFetch();
    runScript();
    await announce({ scope: SCOPE, identity: true });
    await announce({ scope: SCOPE, purge: true });
    await announce({ scope: OTHER, purge: true });
    expect(calls[0].init.signal?.aborted).toBe(false);
    expect(earlyMintChanged(SCOPE)).toBe(false);
  });

  it("hands a settled answer over once, with the time its JSON completed", async () => {
    const { calls } = heldFetch();
    runScript();
    calls[0].resolve(Response.json(MINTED));
    await vi.advanceTimersByTimeAsync(0);
    const handoff = takeEarlyMint(SCOPE);
    if (!handoff || handoff === "changed") throw new Error("no handoff");
    const answer = await handoff.settled;
    expect(answer).toMatchObject({ ok: true, payload: MINTED });
    expect(answer.ok && typeof answer.jsonAt).toBe("number");
    expect(takeEarlyMint(SCOPE)).toBeUndefined();
  });

  it("hands a pending request over, and delivers its answer when it lands", async () => {
    const { calls } = heldFetch();
    runScript();
    const handoff = takeEarlyMint(SCOPE);
    if (!handoff || handoff === "changed") throw new Error("no handoff");
    calls[0].resolve(Response.json(MINTED));
    await expect(handoff.settled).resolves.toMatchObject({ ok: true, payload: MINTED });
  });

  it("cancels the request for a viewer it was not started for", () => {
    const { calls } = heldFetch();
    runScript();
    expect(takeEarlyMint(OTHER)).toBeUndefined();
    expect(calls[0].init.signal?.aborted).toBe(true);
    expect(takeEarlyMint(SCOPE)).toBeUndefined();
  });

  it("fails a mint whose JSON is still arriving at the deadline", async () => {
    const { calls } = heldFetch();
    runScript();
    const signal = calls[0].init.signal!;
    calls[0].resolve({ ok: true, json: () => new Promise((_, reject) => signal.addEventListener("abort", () => reject(new Error("aborted")))) });
    const handoff = takeEarlyMint(SCOPE);
    if (!handoff || handoff === "changed") throw new Error("no handoff");
    await vi.advanceTimersByTimeAsync(10_000);
    await expect(handoff.settled).resolves.toEqual({ ok: false });
  });

  it("fails an answer whose JSON completed after the deadline, even if the abort did not stop it", async () => {
    const { calls } = heldFetch();
    runScript();
    const handoff = takeEarlyMint(SCOPE);
    if (!handoff || handoff === "changed") throw new Error("no handoff");
    vi.spyOn(performance, "now").mockReturnValue(performance.now() + 10_001);
    calls[0].resolve(Response.json(MINTED));
    await expect(handoff.settled).resolves.toEqual({ ok: false });
  });

  it("keeps a refused mint as a failure for the provider to report", async () => {
    const { calls } = heldFetch();
    runScript();
    calls[0].resolve(new Response(null, { status: 401 }));
    await vi.advanceTimersByTimeAsync(0);
    const handoff = takeEarlyMint(SCOPE);
    if (!handoff || handoff === "changed") throw new Error("no handoff");
    await expect(handoff.settled).resolves.toEqual({ ok: false });
  });

  it("forgets an unclaimed answer at its renewal boundary", async () => {
    const { calls } = heldFetch();
    runScript();
    calls[0].resolve(Response.json(MINTED));
    await vi.advanceTimersByTimeAsync(240_000);
    expect(takeEarlyMint(SCOPE)).toBeUndefined();
  });

  it("cancels an unclaimed mint when the page is hidden for the back/forward cache, not a claimed one", () => {
    const { calls } = heldFetch();
    runScript();
    window.dispatchEvent(new Event("pagehide"));
    expect(calls[0].init.signal?.aborted).toBe(true);
    delete (document as unknown as { __geEarlyMint?: unknown }).__geEarlyMint;
    runScript();
    takeEarlyMint(SCOPE);
    window.dispatchEvent(new Event("pagehide"));
    expect(calls[1].init.signal?.aborted).toBe(false);
  });

  it("starts nothing for a prerendering document", () => {
    const { fetcher } = heldFetch();
    Object.defineProperty(document, "prerendering", { configurable: true, value: true });
    try { runScript(); } finally { delete (document as unknown as { prerendering?: boolean }).prerendering; }
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("starts nothing without a channel to hear another account on", () => {
    const { fetcher } = heldFetch();
    vi.stubGlobal("BroadcastChannel", undefined);
    runScript();
    expect(fetcher).not.toHaveBeenCalled();
    expect(takeEarlyMint(SCOPE)).toBeUndefined();
  });

  it("starts nothing once a provider found no script and took the slot", () => {
    const { fetcher } = heldFetch();
    expect(takeEarlyMint(SCOPE)).toBeUndefined();
    runScript();
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("is cancelled by signing out before the provider takes it", () => {
    const { calls } = heldFetch();
    runScript();
    cancelEarlyMint();
    expect(calls[0].init.signal?.aborted).toBe(true);
    expect(takeEarlyMint(SCOPE)).toBeUndefined();
  });

  it("keeps a mark on the document it was made on, not on a later slot", () => {
    heldFetch();
    expect(takeEarlyMint(SCOPE)).toBeUndefined();
    announceAccountChange(SCOPE);
    expect(earlyMintChanged(SCOPE)).toBe(true);
    delete (document as unknown as { __geEarlyMint?: unknown }).__geEarlyMint;
    expect(takeEarlyMint(SCOPE)).toBeUndefined();
    expect(earlyMintChanged(SCOPE)).toBe(false);
  });

  it("hands its open channel to the session once", () => {
    heldFetch();
    runScript();
    const channel = adoptEarlyMintChannel();
    expect(channel).toBeInstanceOf(TestChannel);
    expect(adoptEarlyMintChannel()).toBeUndefined();
  });
});
