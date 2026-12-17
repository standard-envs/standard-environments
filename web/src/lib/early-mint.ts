import type { Identity } from "@/contracts";

import { API_BASE_URL } from "./api-base";

/** The cross-tab channel on which a tab announces its account (`BenchmarkSession`). */
export const BENCHMARK_CHANNEL = "ge-benchmark-cache-v1";
// Zero's own connect deadline (CONNECT_TIMEOUT_MS, 10 s), applied to the token mint that comes before the connect.
export const TOKEN_DEADLINE_MS = 10_000;
/** A token lives 300 s; it is renewed 240 s after its request started, 60 s before it expires. */
export const RENEW_AFTER_MS = 240_000;
/** The token mint both the early script and the ordinary mint post to. */
export const SYNC_TOKEN_PATH = `${API_BASE_URL}/sync/token`;
/** The window event that tells a mounted `BenchmarkSession` the server named another account. */
const ACCOUNT_CHANGED_EVENT = "ge-account-changed";

/** The identity fields that decide which rows a read may show; the cache, the session and the mint compare these. */
export function viewerScope(identity: Pick<Identity, "userId" | "role" | "canReview">): string {
  return JSON.stringify([identity.userId, identity.role, identity.canReview]);
}

/** A mint answer kept for the provider: the payload with its JSON completion time, or a failure. */
export type EarlyAnswer = { ok: true; payload: unknown; jsonAt: number } | { ok: false };
/** The document's mint, handed over once: when its request started, its answer, and how to abandon it. */
export type EarlyHandoff = { startedAt: number; settled: Promise<EarlyAnswer>; abort: () => void };
/** The document slot the script fills; `changed` is the credential-free mark: the viewer that heard of another account. */
type EarlyMintSlot = {
  take(scope: string): EarlyHandoff | "changed" | undefined;
  cancel(): void;
  adopt(): BroadcastChannel | undefined;
  changed?: string;
};

/**
 * Starts the token mint while the verified document parses and keeps its answer for one take.
 * A static classic script: no token, viewer value or request data is ever part of its text.
 */
export const EARLY_MINT_SCRIPT = `(function (d, path, deadline, name, renewAfter) {
  const script = d.currentScript, scope = script && script.getAttribute("data-scope");
  if (!scope || d.__geEarlyMint || d.prerendering || typeof BroadcastChannel !== "function") return;
  let channel;
  try { channel = new BroadcastChannel(name); } catch (e) { return; }
  const controller = new AbortController(), started = performance.now();
  let state = "pending", answer, deliver, expiry, slot;
  const timer = setTimeout(function () { controller.abort(); }, deadline);
  function close() { if (channel) channel.close(); channel = undefined; }
  function forget() { answer = undefined; clearTimeout(expiry); removeEventListener("pagehide", hide); }
  function cancel() {
    if (state === "gone") return;
    state = "gone"; forget(); controller.abort(); close();
    if (deliver) deliver({ ok: false });
    deliver = undefined;
  }
  function hide() { if (state !== "taken") cancel(); }
  function finish(value) {
    clearTimeout(timer);
    if (value.ok && performance.now() - started > deadline) value = { ok: false };
    if (state === "taken" && deliver) { deliver(value); deliver = undefined; return; }
    if (state !== "pending") return;
    state = "settled"; answer = value;
    if (value.ok) expiry = setTimeout(function () { state = "gone"; forget(); }, renewAfter - (performance.now() - started));
  }
  slot = d.__geEarlyMint = {
    take: function (viewer) {
      if (state === "gone") return slot.changed === viewer ? "changed" : undefined;
      if (state === "taken") return undefined;
      if (viewer !== scope) { cancel(); return undefined; }
      const held = answer, was = state;
      forget();
      state = "taken";
      return { startedAt: started, abort: function () { controller.abort(); },
        settled: was === "settled" ? Promise.resolve(held) : new Promise(function (resolve) { deliver = resolve; }) };
    },
    cancel: cancel,
    adopt: function () { const held = channel; channel = undefined; return held; }
  };
  channel.onmessage = function (event) {
    const data = event.data;
    if (!data || !data.identity || data.scope === scope) return;
    slot.changed = scope; cancel();
  };
  addEventListener("pagehide", hide);
  fetch(path, { method: "POST", cache: "no-store", credentials: "same-origin", signal: controller.signal })
    .then(function (response) { if (!response.ok) throw new Error("refused"); return response.json(); })
    .then(function (payload) { finish({ ok: true, payload: payload, jsonAt: performance.now() }); }, function () { finish({ ok: false }); });
})(document, ${JSON.stringify(SYNC_TOKEN_PATH)}, ${TOKEN_DEADLINE_MS}, ${JSON.stringify(BENCHMARK_CHANNEL)}, ${RENEW_AFTER_MS});`;

/** The slot on this document, if the script or a provider has written one. */
const slotHolder = () => document as unknown as { __geEarlyMint?: EarlyMintSlot };
/** What a provider leaves behind, one per document: a later script sees the slot taken and starts nothing. */
const spent = (): EarlyMintSlot => ({ take: () => undefined, cancel: () => undefined, adopt: () => undefined });

/** Take this document's early mint for *scope* once; a take finding none leaves the slot spent too. */
export function takeEarlyMint(scope: string): EarlyHandoff | "changed" | undefined {
  const holder = slotHolder();
  if (!holder.__geEarlyMint) holder.__geEarlyMint = spent();
  return holder.__geEarlyMint.take(scope);
}

/** Abandon an unclaimed early mint, as signing out does before the account goes. */
export function cancelEarlyMint(): void {
  slotHolder().__geEarlyMint?.cancel();
}

/** The script's open channel, handed to `BenchmarkSession` once so no message falls between two channels. */
export function adoptEarlyMintChannel(): BroadcastChannel | undefined {
  return slotHolder().__geEarlyMint?.adopt();
}

/** Whether *scope*'s page heard of another account, from another tab or the server, before its session took over. */
export function earlyMintChanged(scope: string): boolean {
  return slotHolder().__geEarlyMint?.changed === scope;
}

/** The server minted for another account than *scope*: mark the document and tell a mounted session to block. */
export function announceAccountChange(scope: string): void {
  const slot = slotHolder().__geEarlyMint;
  if (slot) slot.changed = scope;
  window.dispatchEvent(new Event(ACCOUNT_CHANGED_EVENT));
}

/** Call *onChange* when the server names another account; returns the unsubscribe. */
export function onAccountChange(onChange: () => void): () => void {
  window.addEventListener(ACCOUNT_CHANGED_EVENT, onChange);
  return () => window.removeEventListener(ACCOUNT_CHANGED_EVENT, onChange);
}

/** The scope fields a mint answer carries: all three, none (an API older than them), or a malformed set. */
export function mintedScope(payload: object): string | "legacy" | "malformed" {
  const fields = payload as { user_id?: unknown; role?: unknown; can_review?: unknown };
  const named = ["user_id", "role", "can_review"].filter((key) => key in payload).length;
  if (named === 0) return "legacy";
  if (named !== 3 || typeof fields.user_id !== "string" || typeof fields.role !== "string" || typeof fields.can_review !== "boolean") return "malformed";
  return JSON.stringify([fields.user_id, fields.role, fields.can_review]);
}

/** The `sub` claim a sync token names, read only to compare with the page's viewer: this is not verification.
 *  Undefined when the token is not a JWT with a string `sub`. */
export function tokenSubject(token: string): string | undefined {
  try {
    const bytes = Uint8Array.from(atob((token.split(".")[1] ?? "").replace(/-/g, "+").replace(/_/g, "/")), (char) => char.charCodeAt(0));
    const claims: unknown = JSON.parse(new TextDecoder().decode(bytes));
    return claims && typeof claims === "object" && "sub" in claims && typeof claims.sub === "string" ? claims.sub : undefined;
  } catch {
    return undefined;
  }
}

/** Milliseconds until a token must be renewed, by the page's monotonic clock since its request started.
 *  The server's `expires_at` is not compared with `Date.now()`: a page clock running ahead would fail every mint. */
export function renewIn(startedAt: number): number {
  return RENEW_AFTER_MS - (performance.now() - startedAt);
}
