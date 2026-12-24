import { createContext, useContext, useEffect } from "react";

import { pageLabel } from "./page-label";
import registry from "./page-reads.json";

/** Why a read answered from REST: one key of the registry, which holds every reason once. */
export type FallbackReason = keyof typeof registry.reasons;

/** One page view's clock: where the page is, when it began, and what it has already reported. */
type Navigation = { key: string; path: string; view: string | null; nav: "hard" | "soft"; origin: number; firstRowsAt?: number; marked: boolean; reported: Set<string> };

let navigation: Navigation | undefined;
// Zero's own milestones belong to the client, not to a page, so a soft navigation finds them already passed.
let tokenAt: number | undefined;
let connectedAt: number | undefined;

/** Tell the usage route something: a beacon the browser sends even as the page leaves, or one plain fetch when it refuses that. */
function send(body: object): void {
  const payload = JSON.stringify(body);
  try { if (navigator.sendBeacon("/api/usage/page-reads", payload)) return; } catch { /* the browser threw; the fetch below is the one fallback */ }
  try {
    void fetch("/api/usage/page-reads", { method: "POST", body: payload, headers: { "content-type": "application/json" } })
      .then((response) => { if (!response.ok) console.warn(`Page-read report refused (${response.status}).`); })
      .catch(() => console.warn("Page-read report could not be sent."));
  } catch { console.warn("Page-read report could not be sent."); }
}

let seen: string | undefined;

/** Begin a page view when the document's path or view differs from the one timed; a sort or an offset is not one. */
export function startNavigation(): void {
  if (typeof window === "undefined" || window.location.href === seen) return;
  seen = window.location.href;
  const label = pageLabel(seen);
  if (!label) return;
  const key = `${label.page}?${label.view ?? ""}`;
  if (navigation?.key === key) return;
  // A hard load counts from the browser's own start (`performance.now()` is zero there).
  // Review finding shown invalid: pages outside the shell (`/`, `/auth/*`, `/blog/*`) reach app pages only through server redirects, so the first call is always a document load.
  navigation = { key, path: label.page, view: label.view, nav: navigation ? "soft" : "hard", origin: navigation ? performance.now() : 0, marked: false, reported: new Set() };
}

/** The page view in progress, begun now if the address has moved on, as a view switch moves it before the shell notices. */
function current(): Navigation | undefined {
  startNavigation();
  return navigation;
}

/** Milliseconds from the page view's start to *at*, zero for a milestone it found already passed; null if it never came. */
const since = (nav: Navigation, at: number | undefined): number | null => (at === undefined ? null : Math.round(Math.max(0, at - nav.origin)));

/** The sync token came back: now, or *at*, when its JSON completed before the page could take it. */
export function markToken(at = performance.now()): void {
  tokenAt ??= at;
}

/** The Zero client reported connected. */
export function markConnected(): void {
  connectedAt ??= performance.now();
}

/** A Zero read delivered rows to this page view; the spec's `first_rows_ms` is the first read of any kind (review finding shown invalid). */
export function markFirstRows(): void {
  const nav = current();
  if (nav) nav.firstRowsAt ??= performance.now();
}

// Review note: the one listener, useTabCode's, only schedules a callback, so none can throw at the mark.
const afterMark = new Set<() => void>();

/** Run *then* once this page view's content is on screen, at once when it already is; returns the undo. */
export function afterContent(then: () => void): () => void {
  if (current()?.marked) then();
  else afterMark.add(then);
  return () => void afterMark.delete(then);
}

/** The page's primary data is on screen: send its `page_load` once, and ignore later calls until the next page view. */
export function markContent(): void {
  const nav = current();
  if (!nav || nav.marked) return;
  nav.marked = true;
  send({ kind: "load", path: nav.path, view: nav.view, nav: nav.nav, contentMs: since(nav, performance.now()), tokenMs: since(nav, tokenAt), connectedMs: since(nav, connectedAt), firstRowsMs: since(nav, nav.firstRowsAt) });
  for (const then of afterMark) then();
  afterMark.clear();
}

/** False inside a view kept mounted behind `hidden`, so the view on screen is the only one that times a page view. */
export const ViewShown = createContext(true);

/** Mark content on each render once *ready* and shown: a page that stays mounted across a page view still marks the next one. */
export function useMarkContent(ready: boolean): void {
  const shown = useContext(ViewShown);
  useEffect(() => { if (ready && shown) markContent(); });
}

/** What a page shows for a query: its answer, the failure that replaced it, or the wait for either. */
export type QueryView = "loading" | "failed" | "content";

/** The view a query's page renders: a failed read replaces cached data unless *keepsData* says that error leaves it on screen. */
export function queryView(
  query: { data: unknown; error: unknown },
  { keepsData = false }: { keepsData?: boolean | ((error: unknown) => boolean) } = {},
): QueryView {
  if (query.error) {
    const kept = query.data !== undefined && (typeof keepsData === "function" ? keepsData(query.error) : keepsData);
    return kept ? "content" : "failed";
  }
  return query.data === undefined ? "loading" : "content";
}

/** Say a read answered from REST, once for each page view, read and reason. */
export function reportFallback(read: string, reason: FallbackReason): void {
  const nav = current();
  const key = `${read}|${reason}`;
  if (!nav || nav.reported.has(key)) return;
  nav.reported.add(key);
  send({ kind: "fallback", path: nav.path, view: nav.view, read, reason });
}

/** Report a named read's REST fallback on each render, so a read kept across a page view reports it again; a read with no name overlays REST and reports nothing. */
export function useReportFallback(read: string | undefined, reason: FallbackReason | undefined): void {
  useEffect(() => { if (read && reason) reportFallback(read, reason); });
}
