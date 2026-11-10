"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { DOCS_TARGETS, docsRouteTarget, docsTargetHostsPath, type DocsTargetKey } from "./docs-targets";

type DocsHistoryMode = "push" | "replace";
type DocsState = {
  contextTarget: DocsTargetKey | undefined;
  followedTarget: { key: DocsTargetKey; source: string; arrived: boolean } | undefined; clearFollowedTarget: () => void;
  open: boolean; setOpen: (value: boolean) => void;
  slug: string; selectedSlug: string | undefined; blockId: string | undefined; select: (slug: string, blockId?: string, historyMode?: DocsHistoryMode) => void;
  follow: boolean; setFollow: (value: boolean) => void;
  showInApp: (key: DocsTargetKey, origin?: "manual" | "automatic") => void; appNotice: string | undefined;
};
const DocsContext = createContext<DocsState | null>(null);
export const DOCS_MODAL_QUERY = "(max-width: 1023px)";

/** Restore only layout preferences; document text never enters browser storage. */
function preference(key: string): boolean {
  try { return localStorage.getItem(key) === "true"; } catch { return false; }
}

/** The app's own location: its path and query without the reader's `docs` and `docsBlock`. */
function appLocation(url: URL): string {
  const params = new URLSearchParams(url.search);
  params.delete("docs"); params.delete("docsBlock");
  const search = params.toString();
  return search ? `${url.pathname}?${search}` : url.pathname;
}

/** Whether an ordinary click on an app link starts a navigation away from the current location. */
function startsAppNavigation(event: MouseEvent): boolean {
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return false;
  // Review note: only workspace links count. A follow fires only from controls inside docs targets,
  // which all sit in the workspace, and the reader's own links pick a guide without navigating the app.
  const link = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>("[data-docs-workspace] a[href]") : null;
  if (!link || link.hasAttribute("download") || (link.target && link.target !== "_self")) return false;
  const url = new URL(link.href, window.location.href);
  return url.origin === window.location.origin && appLocation(url) !== appLocation(new URL(window.location.href));
}

/** Keep a reveal on its initial route until it reaches the destination family. */
function pendingPathAllowed(pathname: string, pending: { key: string; source: string; arrived: boolean }): boolean {
  return docsTargetHostsPath(pending.key, pathname) || (!pending.arrived && pathname === pending.source);
}

/** Exclude elements hidden by their own or an ancestor's presentation. */
function isVisible(node: HTMLElement, ignoreWorkspaceInert = false): boolean {
  for (let current: HTMLElement | null = node; current; current = current.parentElement) {
    if (current.hidden || (current.hasAttribute("inert") && !(ignoreWorkspaceInert && current.hasAttribute("data-docs-workspace"))) || current.getAttribute("aria-hidden") === "true") return false;
    const style = getComputedStyle(current);
    if (style.display === "none" || style.visibility === "hidden" || style.visibility === "collapse") return false;
  }
  return true;
}

/** Check whether a rendered control intersects its scroll container and the viewport. */
function inView(node: HTMLElement): boolean {
  const rect = node.getBoundingClientRect();
  const height = window.innerHeight || document.documentElement.clientHeight || 0;
  if (rect.bottom <= 0 || (height > 0 && rect.top >= height)) return false;
  const scroller = node.closest<HTMLElement>("[data-docs-scroll-root]");
  if (!scroller) return true;
  const bounds = scroller.getBoundingClientRect();
  return bounds.height <= 0 || (rect.bottom > bounds.top && rect.top < bounds.bottom);
}

/** Choose a visible, contextual control on the current route when opening Docs. */
function openingContext(pathname: string, last: DocsTargetKey | undefined): DocsTargetKey | undefined {
  const candidates = Array.from(document.querySelectorAll<HTMLElement>("[data-docs-target]:not([data-docs-workspace])")).filter(/** Keep visible contextual controls in the current route family. */ (node) => {
    const target = DOCS_TARGETS.find(/** Find the registered documentation target. */ (item) => item.key === node.dataset.docsTarget);
    return target && ("hostPaths" in target || "hostExactPaths" in target || "contextNotice" in target) && docsTargetHostsPath(target.key, pathname) && isVisible(node) && node.getClientRects().length > 0;
  });
  const inViewCandidates = candidates.filter(inView);
  const pool = inViewCandidates.length > 0 ? inViewCandidates : candidates;
  const params = new URLSearchParams(window.location.search);
  const viewSection = params.get("view") ?? (params.has("file") ? "files" : null);
  const key = (candidates.find(/** Prefer the most recently used contextual target. */ (node) => node.dataset.docsTarget === last) ?? pool.find(/** Prefer the task section addressed by the current URL query. */ (node) => Boolean(viewSection && node.dataset.taskSection === viewSection)) ?? pool[0])?.dataset.docsTarget;
  return DOCS_TARGETS.find(/** Match a registered contextual key. */ (target) => target.key === key)?.key;
}

/** Supply persistent layout and URL-addressable selections to the shell and reader. */
export function DocsProvider({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const [open, updateOpen] = useState(false);
  const [follow, updateFollow] = useState(false);
  const initialized = useRef(false);
  const revealingFocus = useRef(false);
  const lastContext = useRef<DocsTargetKey | undefined>(undefined);
  // Next discards a pending navigation when history is replaced, so no docs write runs until the app moves.
  const hold = useRef<{ from: string; href: string } | undefined>(undefined);
  const heldWrite = useRef<URL | undefined>(undefined);
  const replaceDocsUrl = useCallback(/** Replace history with a docs URL, or hold it while an app link's navigation is pending. */ (url: URL) => {
    if (hold.current?.from === appLocation(url)) heldWrite.current = url;
    else window.history.replaceState(null, "", url);
  }, []);
  const releaseHold = useCallback(/** End a navigation hold, writing its held docs parameters when the click only jumped within the page. */ (replay: boolean) => {
    const held = heldWrite.current;
    hold.current = undefined; heldWrite.current = undefined;
    if (!held || !replay) return;
    const url = new URL(window.location.href);
    for (const name of ["docs", "docsBlock"]) {
      const value = held.searchParams.get(name);
      if (value === null) url.searchParams.delete(name); else url.searchParams.set(name, value);
    }
    window.history.replaceState(null, "", url);
  }, []);
  const contextVersion = useRef(0);
  const closedContextVersion = useRef(0);
  const searchParams = useSearchParams();
  const query = searchParams.toString();
  const [selection, setSelection] = useState({ slug: "", blockId: undefined as string | undefined, pathname: "" });
  const [pendingTarget, setPendingTarget] = useState<{ key: DocsTargetKey; source: string; arrived: boolean; origin: "manual" | "automatic" }>();
  const [appNotice, setAppNotice] = useState<string>();
  const [followedTarget, setFollowedTarget] = useState<{ key: DocsTargetKey; source: string; arrived: boolean }>();
  const clearFollowedTarget = useCallback(/** Clear a followed target after it is resolved. */ () => setFollowedTarget(undefined), []);
  const [openingTarget, setOpeningTarget] = useState<{ pathname: string; key: DocsTargetKey | undefined }>();
  const slug = selection.slug || docsRouteTarget(pathname)?.slug || "getting-started";
  const setOpen = useCallback(/** Update the dock visibility preference. */ (value: boolean, explicitSelection = false) => {
    if (value && !open) {
      const path = window.location.pathname;
      const key = openingContext(path, lastContext.current);
      setOpeningTarget({ pathname: path, key });
      if (!explicitSelection && follow && !new URL(window.location.href).searchParams.has("docs") && key && key === lastContext.current && contextVersion.current > closedContextVersion.current) {
        setFollowedTarget({ key, source: path, arrived: docsTargetHostsPath(key, path) });
      }
    }
    if (!value && open) closedContextVersion.current = contextVersion.current;
    updateOpen(value);
    if (!value && typeof window !== "undefined") {
      const url = new URL(window.location.href);
      if (url.hash && url.searchParams.has("docs") && !url.searchParams.has("docsBlock")) url.hash = "";
      url.searchParams.delete("docs");
      url.searchParams.delete("docsBlock");
      replaceDocsUrl(url);
    }
    try { localStorage.setItem("ge.docs.open", String(value)); } catch { /* Layout still works without storage. */ }
  }, [open, follow, replaceDocsUrl]);
  const setFollow = useCallback(/** Update the follow preference. */ (value: boolean) => {
    updateFollow(value);
    if (!value) {
      setFollowedTarget(undefined);
      if (pendingTarget?.origin === "automatic") { setPendingTarget(undefined); setAppNotice(undefined); }
    }
    try { localStorage.setItem("ge.docs.follow", String(value)); } catch { /* Layout still works without storage. */ }
  }, [pendingTarget]);
  const select = useCallback(/** Select a guide and update its URL. */ (pageSlug: string, blockId?: string, historyMode: DocsHistoryMode = "push") => {
    if (historyMode === "push") { setPendingTarget(undefined); setFollowedTarget(undefined); setAppNotice(undefined); }
    setSelection({ slug: pageSlug, blockId, pathname: window.location.pathname });
    setOpen(true, true);
    const url = new URL(window.location.href);
    if (url.hash && url.searchParams.has("docs") && !url.searchParams.has("docsBlock")) url.hash = "";
    url.searchParams.set("docs", pageSlug);
    url.searchParams.set("docsBlock", blockId ?? "");
    if (historyMode === "replace") replaceDocsUrl(url);
    else window.history.pushState(null, "", url);
  }, [setOpen, replaceDocsUrl]);
  useEffect(/** Restore the selected passage on navigation. */ () => {
    /** Restore a direct passage link or the user's previous layout. */
    function restore(event?: PopStateEvent) {
      if (hold.current) {
        // Review note: while held the URL is unchanged, so the skipped resync and pruning would change nothing.
        const here = new URL(window.location.href);
        const stayed = hold.current.from === appLocation(here);
        if (stayed && event?.type !== "popstate") return;
        // Only the click's own hash jump keeps the exact path and query; Back to another entry drops the write.
        releaseHold(stayed && hold.current.href === `${here.pathname}${here.search}`);
      }
      const url = new URL(window.location.href);
      setOpeningTarget(/** Discard context captured on a different route. */ (previous) => previous && previous.pathname !== url.pathname ? undefined : previous);
      setFollowedTarget(/** Keep a followed target only while navigation reaches its host. */ (pending) => {
        if (!pending) return pending;
        const inHost = docsTargetHostsPath(pending.key, url.pathname);
        if (!inHost && (pending.arrived || url.pathname !== pending.source)) return undefined;
        return inHost && !pending.arrived ? { ...pending, arrived: true } : pending;
      });
      const selected = url.searchParams.get("docs") ?? "";
      let hash = "";
      try { hash = decodeURIComponent(url.hash.slice(1)); } catch { /* Ignore malformed legacy anchors. */ }
      const blockId = selected ? (url.searchParams.has("docsBlock") ? url.searchParams.get("docsBlock") || undefined : hash || undefined) : undefined;
      if (event?.type === "popstate" && (selection.slug !== selected || selection.blockId !== blockId)) {
        setPendingTarget(undefined); setAppNotice(undefined); setFollowedTarget(undefined);
      }
      if (url.searchParams.has("docs")) {
        if (!url.hash && !url.searchParams.has("docsBlock")) {
          url.searchParams.set("docsBlock", "");
          replaceDocsUrl(url);
        }
        setSelection(/** Preserve the selected documentation passage. */ (previous) => previous.slug === selected && previous.blockId === blockId && previous.pathname === url.pathname ? previous : { slug: selected, blockId, pathname: url.pathname });
        if (!selected) setOpeningTarget({ pathname: url.pathname, key: openingContext(url.pathname, lastContext.current) });
        updateOpen(true);
      } else if (event?.type === "popstate") {
        setSelection({ slug: "", blockId: undefined, pathname: url.pathname });
        updateOpen(preference("ge.docs.open"));
      } else if (!initialized.current) {
        const savedOpen = preference("ge.docs.open");
        if (savedOpen) setOpeningTarget({ pathname: url.pathname, key: openingContext(url.pathname, lastContext.current) });
        updateOpen(savedOpen);
      } else if (open && selection.slug && (!follow || selection.pathname === pathname || Boolean(pendingTarget && pendingPathAllowed(pathname, pendingTarget)))) {
        url.searchParams.set("docs", selection.slug);
        url.searchParams.set("docsBlock", selection.blockId ?? "");
        replaceDocsUrl(url);
      }
      if (!initialized.current) updateFollow(preference("ge.docs.follow"));
      initialized.current = true;
    }
    restore();
    window.addEventListener("popstate", restore);
    return /** Remove the registered event listener. */ () => window.removeEventListener("popstate", restore);
  }, [pathname, query, open, follow, pendingTarget, selection.slug, selection.blockId, selection.pathname, replaceDocsUrl, releaseHold]);
  useEffect(/** Hold docs history writes while an app link's navigation is pending. */ () => {
    /** Write the held guide after a hash-only jump, which starts no navigation. */
    function hashJump() { releaseHold(true); }
    /** Record the location an app link click is leaving. */
    function noteNavigation(event: MouseEvent) {
      if (!startsAppNavigation(event)) return;
      const here = new URL(window.location.href);
      hold.current = { from: appLocation(here), href: `${here.pathname}${here.search}` };
    }
    // Review note: a later plain click does not end the hold, since its own write (closing the dock)
    // would then discard a tab still loading. The one in-workspace link that never navigates and never
    // jumps to a hash is the campaign grid's drag guard, which sits under no docs target, so no follow
    // write waits on it; its hold ends at the next location change.
    // Capture, so the hold exists before a page handler can jump to a hash in the same click.
    document.addEventListener("click", noteNavigation, true);
    window.addEventListener("hashchange", hashJump);
    return /** Remove the registered event listeners. */ () => { document.removeEventListener("click", noteNavigation, true); window.removeEventListener("hashchange", hashJump); };
  }, [releaseHold]);
  useEffect(/** Remember the last focused contextual control. */ () => {
    /** Remember the last contextual control even while Docs is closed. */
    function remember(event: Event) {
      if (revealingFocus.current) return;
      const node = event.target instanceof Element ? event.target.closest<HTMLElement>("[data-docs-target]:not([data-docs-workspace])") : null;
      const target = DOCS_TARGETS.find(/** Find the registered documentation target. */ (item) => item.key === node?.dataset.docsTarget);
      if (node && target && ("hostPaths" in target || "hostExactPaths" in target || "contextNotice" in target)) { lastContext.current = target.key; contextVersion.current += 1; }
    }
    document.addEventListener("focusin", remember);
    document.addEventListener("click", remember);
    return /** Remove the registered event listener. */ () => { document.removeEventListener("focusin", remember); document.removeEventListener("click", remember); };
  }, []);
  useEffect(/** Follow app targets only while the reader and follow mode are open. */ () => {
    if (!open || !follow) return;
    /** Follow declared targets without canceling the app's ordinary interactions. */
    function followTarget(event: MouseEvent | FocusEvent) {
      if (revealingFocus.current) return;
      const element = event.target instanceof Element ? event.target.closest<HTMLElement>("[data-docs-follow-target], [data-docs-target]:not([data-docs-workspace])") : null;
      const key = element?.dataset.docsFollowTarget ?? element?.dataset.docsTarget;
      const target = DOCS_TARGETS.find(/** Find the registered documentation target. */ (item) => item.key === key);
      if (!target) return;
      setFollowedTarget({ key: target.key, source: window.location.pathname, arrived: docsTargetHostsPath(target.key, window.location.pathname) });
    }
    document.addEventListener("click", followTarget);
    document.addEventListener("focusin", followTarget);
    return /** Remove the registered event listener. */ () => {
      document.removeEventListener("click", followTarget);
      document.removeEventListener("focusin", followTarget);
    };
  }, [open, follow]);
  useEffect(/** Reveal a pending app target when it mounts. */ () => {
    if (!pendingTarget) return;
    const pending = pendingTarget;
    /** Reveal registered elements when React mounts them, without polling the page. */
    function reveal() {
      const currentPath = window.location.pathname;
      if (!pendingPathAllowed(currentPath, pending)) { setPendingTarget(undefined); setAppNotice(undefined); return; }
      if (!pending.arrived && docsTargetHostsPath(pending.key, currentPath)) setPendingTarget({ ...pending, arrived: true });
      const node = Array.from(document.querySelectorAll<HTMLElement>(`[data-docs-target="${pending.key}"]`)).find(/** Find the first visible matching control. */ (node) => isVisible(node));
      if (!node) {
        const toggle = Array.from(document.querySelectorAll<HTMLElement>(`[data-docs-follow-target="${pending.key}"][aria-pressed="false"]`)).find(/** Find an inactive tab toggle for this target. */ (item) => isVisible(item));
        if (toggle) {
          revealingFocus.current = true;
          try { toggle.click(); } finally { revealingFocus.current = false; }
        }
        return;
      }
      for (let current: HTMLElement | null = node; current; current = current.parentElement) {
        if (current instanceof HTMLDetailsElement) current.open = true;
      }
      node.scrollIntoView({ block: "center", behavior: "smooth" });
      revealingFocus.current = true;
      try { node.focus({ preventScroll: true }); } finally { revealingFocus.current = false; }
      node.animate?.([{ outline: "3px solid var(--accent)" }, { outline: "3px solid transparent" }], { duration: 1800 });
      setSelection(/** Preserve the selected documentation passage after the reveal. */ (previous) => previous.pathname === window.location.pathname ? previous : { ...previous, pathname: window.location.pathname });
      setPendingTarget(undefined);
      setAppNotice(undefined);
    }
    reveal();
    const observer = new MutationObserver(reveal);
    observer.observe(document.querySelector("[data-docs-workspace]") ?? document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["hidden", "inert", "aria-hidden", "class", "style"] });
    return /** Disconnect the observer. */ () => observer.disconnect();
  }, [pendingTarget, pathname, open]);
  const showInApp = useCallback(/** Reveal a registered target in the app. */ (key: DocsTargetKey, origin: "manual" | "automatic" = "manual") => {
    const target = DOCS_TARGETS.find(/** Find the registered documentation target. */ (item) => item.key === key);
    if (!target) return;
    const narrow = window.matchMedia?.(DOCS_MODAL_QUERY).matches ?? false;
    const closeForReveal = narrow && origin === "manual";
    const mounted = Array.from(document.querySelectorAll<HTMLElement>(`[data-docs-target="${key}"]`)).find(/** Find a target under a workspace about to leave inert mode. */ (node) => isVisible(node, closeForReveal));
    // An explicit narrow reveal dismisses the modal without a query that reopens it.
    if (closeForReveal) {
      setOpen(false);
      setSelection(/** Preserve the selected documentation passage. */ (previous) => ({ ...previous, pathname: mounted ? window.location.pathname : target.href }));
    }
    const pending = { key, origin, source: window.location.pathname, arrived: docsTargetHostsPath(key, window.location.pathname) };
    if (mounted) { setAppNotice(undefined); setPendingTarget(pending); }
    else {
      setAppNotice("contextNotice" in target ? target.contextNotice : undefined);
      setPendingTarget(pending);
      const current = new URL(window.location.href);
      const destination = new URL(target.href, current);
      for (const name of ["docs", "docsBlock"]) {
        const value = current.searchParams.get(name);
        if (value !== null) destination.searchParams.set(name, value);
      }
      if (!current.searchParams.has("docsBlock") && current.searchParams.get("docs") === selection.slug && selection.blockId) destination.searchParams.set("docsBlock", selection.blockId);
      const sectionChanged = destination.pathname === current.pathname && destination.searchParams.get("section") !== current.searchParams.get("section");
      if (!docsTargetHostsPath(key, window.location.pathname) || sectionChanged) router.push(`${destination.pathname}${destination.search}${destination.hash}`);
    }
  }, [router, setOpen, selection.slug, selection.blockId]);
  const selectedSlug = selection.slug || undefined;
  const keepSelection = Boolean(searchParams.get("docs")) || Boolean(selection.slug && (!follow || selection.pathname === pathname || Boolean(pendingTarget && pendingPathAllowed(pathname, pendingTarget))));
  const contextTarget = followedTarget?.key ?? (keepSelection ? undefined : (openingTarget?.pathname === pathname ? openingTarget.key : undefined) ?? docsRouteTarget(pathname)?.key);
  const value = useMemo(/** Expose the current context state and actions. */ () => ({ contextTarget, followedTarget, clearFollowedTarget, open, setOpen, slug, selectedSlug, blockId: selection.blockId, select, follow, setFollow, showInApp, appNotice }), [contextTarget, followedTarget, clearFollowedTarget, open, setOpen, slug, selectedSlug, selection.blockId, select, follow, setFollow, showInApp, appNotice]);
  return <DocsContext.Provider value={value}>{children}</DocsContext.Provider>;
}

/** Access the documentation state shared by the app shell and its reader. */
export function useDocs(): DocsState {
  const value = useContext(DocsContext);
  if (!value) throw new Error("Docs must render inside DocsProvider");
  return value;
}
