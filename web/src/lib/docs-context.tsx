"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { DOCS_TARGETS, docsRouteTarget } from "./docs-targets";

type DocsHistoryMode = "push" | "replace";
type DocsState = {
  contextTarget: string | undefined;
  open: boolean; setOpen: (value: boolean) => void;
  slug: string; selectedSlug: string | undefined; blockId: string | undefined; select: (slug: string, blockId?: string, historyMode?: DocsHistoryMode) => void;
  follow: boolean; setFollow: (value: boolean) => void;
  showInApp: (key: string) => void; appNotice: string | undefined;
};
const DocsContext = createContext<DocsState | null>(null);
export const DOCS_MODAL_QUERY = "(max-width: 1023px)";

/** Restore only layout preferences; document text never enters browser storage. */
function preference(key: string): boolean {
  try { return localStorage.getItem(key) === "true"; } catch { return false; }
}

/** Keep a reveal on its initial route until it reaches the destination family. */
function pendingPathAllowed(pathname: string, pending: { source: string; destination: string; arrived: boolean }): boolean {
  return pathname === pending.destination || pathname.startsWith(`${pending.destination}/`) || (!pending.arrived && pathname === pending.source);
}

/** Choose a visible, contextual control on the current route when opening Docs. */
function openingContext(pathname: string, last: HTMLElement | null): string | undefined {
  const candidates = Array.from(document.querySelectorAll<HTMLElement>("[data-docs-target]")).filter(/** Keep visible contextual controls in the current route family. */ (node) => {
    const target = DOCS_TARGETS.find(/** Find the registered documentation target. */ (item) => item.key === node.dataset.docsTarget);
    return target && "contextNotice" in target && (pathname === target.href || pathname.startsWith(`${target.href}/`)) && !node.closest("[hidden], [inert], [aria-hidden='true']") && node.getClientRects().length > 0;
  });
  return (last && candidates.includes(last) ? last : candidates[0])?.dataset.docsTarget;
}

/** Supply persistent layout and URL-addressable selections to the shell and reader. */
export function DocsProvider({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const [open, updateOpen] = useState(false);
  const [follow, updateFollow] = useState(false);
  const initialized = useRef(false);
  const revealingFocus = useRef(false);
  const lastContext = useRef<HTMLElement | null>(null);
  const searchParams = useSearchParams();
  const query = searchParams.toString();
  const [selection, setSelection] = useState({ slug: "", blockId: undefined as string | undefined, pathname: "" });
  const [pendingTarget, setPendingTarget] = useState<{ key: string; source: string; destination: string; arrived: boolean }>();
  const [appNotice, setAppNotice] = useState<string>();
  const [openingTarget, setOpeningTarget] = useState<{ pathname: string; key: string | undefined }>();
  const slug = selection.slug || docsRouteTarget(pathname)?.slug || "getting-started";
  const setOpen = useCallback(/** Update the dock visibility preference. */ (value: boolean) => {
    if (value && !open) setOpeningTarget({ pathname: window.location.pathname, key: openingContext(window.location.pathname, lastContext.current) });
    updateOpen(value);
    if (!value && typeof window !== "undefined") {
      const url = new URL(window.location.href);
      url.searchParams.delete("docs");
      url.searchParams.delete("docsBlock");
      window.history.replaceState(null, "", url);
    }
    try { localStorage.setItem("ge.docs.open", String(value)); } catch { /* Layout still works without storage. */ }
  }, [open]);
  const setFollow = useCallback(/** Update the follow preference. */ (value: boolean) => {
    updateFollow(value);
    try { localStorage.setItem("ge.docs.follow", String(value)); } catch { /* Layout still works without storage. */ }
  }, []);
  const select = useCallback(/** Select a guide and update its URL. */ (pageSlug: string, blockId?: string, historyMode: DocsHistoryMode = "push") => {
    if (historyMode === "push") { setPendingTarget(undefined); setAppNotice(undefined); }
    setSelection({ slug: pageSlug, blockId, pathname: window.location.pathname });
    setOpen(true);
    const url = new URL(window.location.href);
    url.searchParams.set("docs", pageSlug);
    if (blockId) url.searchParams.set("docsBlock", blockId);
    else url.searchParams.delete("docsBlock");
    if (historyMode === "replace") window.history.replaceState(null, "", url);
    else window.history.pushState(null, "", url);
  }, [setOpen]);
  useEffect(/** Restore the selected passage on navigation. */ () => {
    /** Restore a direct passage link or the user's previous layout. */
    function restore(event?: PopStateEvent) {
      const url = new URL(window.location.href);
      const selected = url.searchParams.get("docs") ?? "";
      if (url.searchParams.has("docs")) {
        let hash = "";
        try { hash = decodeURIComponent(url.hash.slice(1)); } catch { /* Ignore malformed legacy anchors. */ }
        const blockId = selected ? url.searchParams.get("docsBlock") || hash || undefined : undefined;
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
      }
      if (!initialized.current) updateFollow(preference("ge.docs.follow"));
      initialized.current = true;
    }
    restore();
    window.addEventListener("popstate", restore);
    return /** Remove the registered event listener. */ () => window.removeEventListener("popstate", restore);
  }, [pathname, query]);
  useEffect(/** Remember the last focused contextual control. */ () => {
    /** Remember the last contextual control even while Docs is closed. */
    function remember(event: Event) {
      const node = event.target instanceof Element ? event.target.closest<HTMLElement>("[data-docs-target]") : null;
      const target = DOCS_TARGETS.find(/** Find the registered documentation target. */ (item) => item.key === node?.dataset.docsTarget);
      if (node && target && "contextNotice" in target) lastContext.current = node;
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
      const element = event.target instanceof Element ? event.target.closest<HTMLElement>("[data-docs-target]") : null;
      const key = element?.dataset.docsTarget;
      const target = DOCS_TARGETS.find(/** Find the registered documentation target. */ (item) => item.key === key);
      if (!target) return;
      setSelection({ slug: target.slug, blockId: undefined, pathname: window.location.pathname });
      window.dispatchEvent(new CustomEvent("ge:docs-target", { detail: key }));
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
      if (!pending.arrived && (currentPath === pending.destination || currentPath.startsWith(`${pending.destination}/`))) setPendingTarget({ ...pending, arrived: true });
      const node = document.querySelector<HTMLElement>(`[data-docs-target="${pending.key}"]`);
      if (!node) return;
      node.scrollIntoView({ block: "center", behavior: "smooth" });
      revealingFocus.current = true;
      try { node.focus({ preventScroll: true }); } finally { revealingFocus.current = false; }
      node.animate?.([{ outline: "3px solid var(--accent)" }, { outline: "3px solid transparent" }], { duration: 1800 });
      if (!open) setSelection(/** Preserve the selected documentation passage. */ (previous) => previous.pathname === window.location.pathname ? previous : { ...previous, pathname: window.location.pathname });
      setPendingTarget(undefined);
      setAppNotice(undefined);
    }
    reveal();
    const observer = new MutationObserver(reveal);
    observer.observe(document.body, { childList: true, subtree: true });
    return /** Disconnect the observer. */ () => observer.disconnect();
  }, [pendingTarget, pathname, open]);
  const showInApp = useCallback(/** Reveal a registered target in the app. */ (key: string) => {
    const target = DOCS_TARGETS.find(/** Find the registered documentation target. */ (item) => item.key === key);
    if (!target) return;
    const mounted = document.querySelector<HTMLElement>(`[data-docs-target="${key}"]`);
    // A narrow reveal dismisses the modal; keep its choice without a query that reopens it.
    if (window.matchMedia?.(DOCS_MODAL_QUERY).matches) {
      setOpen(false);
      setSelection(/** Preserve the selected documentation passage. */ (previous) => ({ ...previous, pathname: mounted ? window.location.pathname : target.href }));
    }
    const pending = { key, source: window.location.pathname, destination: target.href, arrived: window.location.pathname === target.href || window.location.pathname.startsWith(`${target.href}/`) };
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
      router.push(`${destination.pathname}${destination.search}${destination.hash}`);
    }
  }, [router, setOpen]);
  const selectedSlug = selection.slug || undefined;
  const keepSelection = Boolean(searchParams.get("docs")) || Boolean(selection.slug && (!follow || selection.pathname === pathname));
  const contextTarget = keepSelection ? undefined : (openingTarget?.pathname === pathname ? openingTarget.key : undefined) ?? docsRouteTarget(pathname)?.key;
  const value = useMemo(/** Expose the current context state and actions. */ () => ({ contextTarget, open, setOpen, slug, selectedSlug, blockId: selection.blockId, select, follow, setFollow, showInApp, appNotice }), [contextTarget, open, setOpen, slug, selectedSlug, selection.blockId, select, follow, setFollow, showInApp, appNotice]);
  return <DocsContext.Provider value={value}>{children}</DocsContext.Provider>;
}

/** Access the documentation state shared by the app shell and its reader. */
export function useDocs(): DocsState {
  const value = useContext(DocsContext);
  if (!value) throw new Error("Docs must render inside DocsProvider");
  return value;
}
