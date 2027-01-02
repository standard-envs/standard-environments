"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { DOCS_TARGETS, docsAppRoute, docsRouteTarget, docsTargetFallbackPath, docsTargetHostsPath, docsTargetMatchesLocation, type DocsTargetKey } from "./docs-targets";
import { subscribeRouterTransitions } from "./router-transitions";

type DocsHistoryMode = "push" | "replace";
type DocsSelectionOrigin = "manual" | "automatic";
type DocsState = {
  contextTarget: DocsTargetKey | undefined;
  followedTarget: { key: DocsTargetKey; source: string; arrived: boolean } | undefined; clearFollowedTarget: () => void;
  open: boolean; setOpen: (value: boolean) => void;
  slug: string; selectedSlug: string | undefined; blockId: string | undefined; select: (slug: string, blockId?: string, historyMode?: DocsHistoryMode, origin?: DocsSelectionOrigin) => void;
  follow: boolean; setFollow: (value: boolean) => void;
  showInApp: (key: DocsTargetKey, origin?: "manual" | "automatic") => void; appNotice: string | undefined;
};
const DocsContext = createContext<DocsState | null>(null);
export const DOCS_MODAL_QUERY = "(max-width: 1279px)";

/** Restore only layout preferences; document text never enters browser storage. */
function preference(key: string): boolean {
  try { return localStorage.getItem(key) === "true"; } catch { return false; }
}

/** The app's own location: its path and query without the reader's `docs` and `docsBlock`. */
function appLocation(url: URL): string {
  return docsAppRoute(url.pathname, url.search);
}

/** Keep a reveal on its initial route and its fallback page until it reaches the destination family. */
function pendingPathAllowed(pathname: string, pending: { key: string; source: string; arrived: boolean }): boolean {
  return docsTargetHostsPath(pending.key, pathname) || docsTargetFallbackPath(pending.key, pathname) || (!pending.arrived && pathname === pending.source);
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

/** Whether a toggle or tab is off. */
function isInactive(item: HTMLElement): boolean {
  return item.getAttribute("aria-pressed") === "false" || item.getAttribute("aria-selected") === "false";
}

/** Find the visible control that brings a target on screen, its own toggle or its view's tab, an inactive one first. */
function revealControl(key: string): HTMLElement | undefined {
  const target = DOCS_TARGETS.find(/** Find the registered documentation target. */ (item) => item.key === key);
  const selectors = [
    `[data-docs-follow-target="${key}"][aria-pressed]`,
    `[data-docs-follow-target="${key}"][aria-selected]`,
  ];
  // Review finding shown invalid: only a benchmark page draws data-docs-view, and a tab for the row's view
  // on any page is the one to open, so scoping the lookup to a strip would add nothing.
  if (target && "view" in target) selectors.push(`[data-docs-view="${target.view}"][aria-selected]`);
  const controls = Array.from(document.querySelectorAll<HTMLElement>(selectors.join(", "))).filter(/** Keep the controls in view. */ (item) => isVisible(item));
  return controls.find(isInactive) ?? controls[0];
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

/** Check whether a mutation adds, removes or changes visibility of a contextual target. */
function touchesContextTarget(record: MutationRecord): boolean {
  if (record.type === "attributes") return record.target instanceof Element && Boolean(record.target.closest("[data-docs-target]") || record.target.querySelector("[data-docs-target]"));
  return [...record.addedNodes, ...record.removedNodes].some(/** Check whether a contextual target was added or removed. */ (node) => node instanceof Element && Boolean(node.matches("[data-docs-target]") || node.querySelector("[data-docs-target]")));
}

/** Choose a visible, contextual control on the current route when opening Docs. */
function openingContext(pathname: string, last: DocsTargetKey | undefined): DocsTargetKey | undefined {
  const candidates = Array.from(document.querySelectorAll<HTMLElement>("[data-docs-target]:not([data-docs-workspace])")).filter(/** Keep visible contextual controls in the current route family. */ (node) => {
    const target = DOCS_TARGETS.find(/** Find the registered documentation target. */ (item) => item.key === node.dataset.docsTarget);
    return target && ("hostPaths" in target || "hostExactPaths" in target || "contextNotice" in target) && docsTargetHostsPath(target.key, pathname) && isVisible(node, true) && node.getClientRects().length > 0;
  });
  const inViewCandidates = candidates.filter(inView);
  const pool = inViewCandidates.length > 0 ? inViewCandidates : candidates;
  const params = new URLSearchParams(window.location.search);
  const search = window.location.search;
  const active = candidates.filter(/** Keep targets whose href matches the active section and tab. */ (node) => Boolean(node.dataset.docsTarget && docsTargetMatchesLocation(node.dataset.docsTarget, pathname, search)));
  const activeInView = active.filter(inView);
  const activePool = activeInView.length > 0 ? activeInView : active;
  const viewSection = params.get("view") ?? (params.has("file") ? "files" : null);
  /** Prefer the candidate whose task section matches the current URL query. */
  const byView = (list: HTMLElement[]) => list.find(/** Prefer the task section addressed by the current URL query. */ (node) => Boolean(viewSection && node.dataset.taskSection === viewSection));
  const lastNode = candidates.find(/** Find the most recently used contextual target. */ (node) => node.dataset.docsTarget === last);
  let picked: HTMLElement | undefined;
  if (active.length > 0) {
    if (lastNode && active.includes(lastNode)) picked = lastNode;
    else picked = byView(activePool) ?? byView(pool) ?? activePool[0];
  } else {
    picked = lastNode ?? byView(pool) ?? pool[0];
  }
  const key = picked?.dataset.docsTarget;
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
  // Next discards a pending navigation when history is written, so docs writes wait until it lands
  // and the last one then moves onto the URL the app reached, whatever docs parameters that carries.
  const navigatingFrom = useRef<string | undefined>(undefined);
  const waitingWrite = useRef<URL | undefined>(undefined);
  const writeDocsUrl = useCallback(/** Write a docs URL to history, or keep it while an app navigation away from it is pending. */ (url: URL, mode: DocsHistoryMode = "replace") => {
    if (navigatingFrom.current === appLocation(url)) { waitingWrite.current = url; return; }
    if (mode === "push") window.history.pushState(null, "", url);
    else window.history.replaceState(null, "", url);
  }, []);
  const endHold = useCallback(/** End a navigation hold, moving its waiting docs parameters onto the current URL when `apply`. */ (apply: boolean) => {
    const waiting = waitingWrite.current;
    navigatingFrom.current = undefined; waitingWrite.current = undefined;
    if (!waiting || !apply) return;
    const url = new URL(window.location.href);
    // A docs write drops a legacy `#block` fragment, so moving one onto a URL that kept it drops it too.
    if (url.hash && !waiting.hash && url.searchParams.has("docs") && !url.searchParams.has("docsBlock")) url.hash = "";
    // Review note: landed `docs` copy the old URL's (drill-down, showInApp) or name the editor return's
    // guide, and a waiting write exists only if the user followed, picked or closed meanwhile, so that
    // latest action wins; keeping landed parameters instead would bring a closed dock back.
    for (const name of ["docs", "docsBlock"]) {
      const value = waiting.searchParams.get(name);
      if (value === null) url.searchParams.delete(name); else url.searchParams.set(name, value);
    }
    // Review note: a pick made meanwhile lands in the navigation's own entry, not one of its own: Next's
    // entry would then have no `docs`, and Back onto it reruns restore() before its popstate listener,
    // which writes the pick back, so the first Back would appear to do nothing.
    if (url.href !== window.location.href) window.history.replaceState(null, "", url);
  }, []);
  const contextVersion = useRef(0);
  const closedContextVersion = useRef(0);
  const searchParams = useSearchParams();
  const query = searchParams.toString();
  const appRoute = docsAppRoute(pathname, query);
  const [selection, setSelection] = useState({ slug: "", blockId: undefined as string | undefined, pathname: "", origin: "manual" as DocsSelectionOrigin, appRoute: "" });
  const [pendingTarget, setPendingTarget] = useState<{ key: DocsTargetKey; source: string; arrived: boolean; origin: "manual" | "automatic"; openedOn?: string }>();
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
      writeDocsUrl(url);
    }
    try { localStorage.setItem("ge.docs.open", String(value)); } catch { /* Layout still works without storage. */ }
  }, [open, follow, writeDocsUrl]);
  const setFollow = useCallback(/** Update the follow preference. */ (value: boolean) => {
    updateFollow(value);
    if (!value) {
      setFollowedTarget(undefined);
      if (pendingTarget?.origin === "automatic") { setPendingTarget(undefined); setAppNotice(undefined); }
    }
    try { localStorage.setItem("ge.docs.follow", String(value)); } catch { /* Layout still works without storage. */ }
  }, [pendingTarget]);
  const select = useCallback(/** Select a guide and update its URL. */ (pageSlug: string, blockId?: string, historyMode: DocsHistoryMode = "push", origin: DocsSelectionOrigin = "manual") => {
    if (historyMode === "push") { setPendingTarget(undefined); setFollowedTarget(undefined); setAppNotice(undefined); }
    setSelection({ slug: pageSlug, blockId, pathname: window.location.pathname, origin, appRoute: docsAppRoute(window.location.pathname, window.location.search) });
    setOpen(true, true);
    const url = new URL(window.location.href);
    if (url.hash && url.searchParams.has("docs") && !url.searchParams.has("docsBlock")) url.hash = "";
    url.searchParams.set("docs", pageSlug);
    url.searchParams.set("docsBlock", blockId ?? "");
    writeDocsUrl(url, historyMode);
  }, [setOpen, writeDocsUrl]);
  useEffect(/** Restore the selected passage on navigation. */ () => {
    /** Restore a direct passage link or the user's previous layout. */
    function restore(event?: PopStateEvent) {
      if (navigatingFrom.current) {
        // Review note: while held the URL still names the old guide, so resyncing from it would undo the
        // follow; the skipped pruning runs once the app moves.
        if (navigatingFrom.current === appLocation(new URL(window.location.href)) && event?.type !== "popstate") return;
        // Back or Forward keeps the traversed entry's own guide.
        endHold(event?.type !== "popstate");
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
          writeDocsUrl(url);
        }
        setSelection(/** Preserve the selected documentation passage. */ (previous) => previous.slug === selected && previous.blockId === blockId && previous.pathname === url.pathname ? previous : { slug: selected, blockId, pathname: url.pathname, origin: "manual", appRoute: docsAppRoute(url.pathname, url.search) });
        if (!selected) setOpeningTarget({ pathname: url.pathname, key: openingContext(url.pathname, lastContext.current) });
        updateOpen(true);
      } else if (event?.type === "popstate") {
        setSelection({ slug: "", blockId: undefined, pathname: url.pathname, origin: "manual", appRoute: docsAppRoute(url.pathname, url.search) });
        updateOpen(preference("ge.docs.open"));
      } else if (!initialized.current) {
        const savedOpen = preference("ge.docs.open");
        if (savedOpen) setOpeningTarget({ pathname: url.pathname, key: openingContext(url.pathname, lastContext.current) });
        updateOpen(savedOpen);
      } else if (open && selection.slug && (!follow || selection.pathname === pathname || Boolean(pendingTarget && pendingPathAllowed(pathname, pendingTarget)))) {
        // Review note: while following, this keeps a selection only on its own path, so a link that changed
        // no guide on its way to a page with none of its own (such as /trials) leaves `docs` out.
        url.searchParams.set("docs", selection.slug);
        url.searchParams.set("docsBlock", selection.blockId ?? "");
        writeDocsUrl(url);
      }
      if (!initialized.current) updateFollow(preference("ge.docs.follow"));
      initialized.current = true;
    }
    restore();
    window.addEventListener("popstate", restore);
    return /** Remove the registered event listener. */ () => window.removeEventListener("popstate", restore);
  }, [pathname, query, open, follow, pendingTarget, selection.slug, selection.blockId, selection.pathname, writeDocsUrl, endHold]);
  useEffect(/** Hold docs history writes while an App Router navigation is pending. */ () => subscribeRouterTransitions(/** Record the location a push or replace leaves. */ (href, type) => {
    // Back or Forward keeps the traversed entry's own guide; Next reports it before React 19 re-renders
    // the provider, whose restore() would otherwise run ahead of its popstate listener.
    if (type === "traverse") { endHold(false); return; }
    const here = new URL(window.location.href);
    // Review note: a navigation to the current location is not held, since no move would end the hold;
    // a docs write that discards it loses only an identical render.
    if (appLocation(new URL(href, here)) === appLocation(here)) endHold(true);
    // Review note: a landing moves the location, a later start or Back replaces or drops the hold, and a
    // navigation Next cannot finish becomes a full page load (completeHardNavigation), so only a server
    // redirect back to this location keeps the hold, until the next navigation.
    else navigatingFrom.current = appLocation(here);
  }), [endHold]);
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
      // A control that opens a guide itself keeps it; the target around it must not replace it (#1795).
      if (event.target instanceof Element && event.target.closest("[data-docs-opens-guide]")) return;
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
  const explicitSelection = selection.origin !== "automatic" && (searchParams.has("docs") || Boolean(selection.slug));
  const automaticSelection = selection.origin === "automatic";
  const automaticPinned = automaticSelection && !follow && Boolean(selection.slug) && selection.appRoute !== appRoute;
  useEffect(/** Refresh opening context for lazy target changes until an explicit guide is selected or Follow-off navigation pins it. */ () => {
    if (!open || followedTarget || explicitSelection || automaticPinned) return;
    /** Recompute the opening target only for mutations that touch a contextual target. */
    function refresh(records?: MutationRecord[]) {
      if (records && !records.some(touchesContextTarget)) return;
      setOpeningTarget(/** Update the opening target only when the route or target changes. */ (previous) => {
        const path = window.location.pathname;
        const key = openingContext(path, lastContext.current);
        if (previous?.pathname === path && previous.key === key) return previous;
        return { pathname: path, key };
      });
    }
    refresh();
    const observer = new MutationObserver(refresh);
    observer.observe(document.querySelector("[data-docs-workspace]") ?? document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["hidden", "inert", "aria-hidden"] });
    return /** Disconnect the observer. */ () => observer.disconnect();
  }, [open, followedTarget, explicitSelection, automaticPinned, selection.slug, pathname, query]);
  useEffect(/** Reveal a pending app target when it mounts. */ () => {
    if (!pendingTarget) return;
    const pending = pendingTarget;
    /** Reveal registered elements when React mounts them, without polling the page. */
    function reveal() {
      const currentPath = window.location.pathname;
      if (!pendingPathAllowed(currentPath, pending)) { setPendingTarget(undefined); setAppNotice(undefined); return; }
      if (!pending.arrived && docsTargetHostsPath(pending.key, currentPath)) setPendingTarget({ ...pending, arrived: true });
      if (pending.openedOn && pending.openedOn !== currentPath) setPendingTarget(/** Forget a page the reveal has left. */ (current) => current && { ...current, openedOn: undefined });
      const node =Array.from(document.querySelectorAll<HTMLElement>(`[data-docs-target="${pending.key}"]`)).find(/** Find the first visible matching control. */ (node) => isVisible(node));
      if (!node) {
        // One click per visit to a page, spent when its tab is found open too, so a tab the user picks next stays.
        const control = pending.openedOn === currentPath ? undefined : revealControl(pending.key);
        if (control) {
          if (isInactive(control)) {
            revealingFocus.current = true;
            try { control.click(); } finally { revealingFocus.current = false; }
          }
          setPendingTarget(/** Record the page this reveal found its tab on. */ (current) => current && { ...current, openedOn: currentPath });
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
      const sectionChanged =
        destination.pathname === current.pathname &&
        (destination.searchParams.get("section") !== current.searchParams.get("section") ||
          destination.searchParams.get("tab") !== current.searchParams.get("tab"));
      if (!docsTargetHostsPath(key, window.location.pathname) || sectionChanged) router.push(`${destination.pathname}${destination.search}${destination.hash}`);
    }
  }, [router, setOpen, selection.slug, selection.blockId]);
  const selectedSlug = selection.slug || undefined;
  const keepSelection = automaticPinned || (!automaticSelection && (Boolean(searchParams.get("docs")) || Boolean(selection.slug && (!follow || selection.pathname === pathname || Boolean(pendingTarget && pendingPathAllowed(pathname, pendingTarget))))));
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
