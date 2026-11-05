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

/** Supply persistent layout and URL-addressable selections to the shell and reader. */
export function DocsProvider({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const [open, updateOpen] = useState(false);
  const [follow, updateFollow] = useState(false);
  const initialized = useRef(false);
  const searchParams = useSearchParams();
  const query = searchParams.toString();
  const [selection, setSelection] = useState({ slug: "", blockId: undefined as string | undefined, pathname: "" });
  const [pendingTarget, setPendingTarget] = useState<string>();
  const [appNotice, setAppNotice] = useState<string>();
  const slug = selection.slug || docsRouteTarget(pathname)?.slug || "getting-started";
  const setOpen = useCallback((value: boolean) => {
    updateOpen(value);
    if (!value && typeof window !== "undefined") {
      const url = new URL(window.location.href);
      url.searchParams.delete("docs");
      url.searchParams.delete("docsBlock");
      window.history.replaceState(null, "", url);
    }
    try { localStorage.setItem("ge.docs.open", String(value)); } catch { /* Layout still works without storage. */ }
  }, []);
  const setFollow = useCallback((value: boolean) => {
    updateFollow(value);
    try { localStorage.setItem("ge.docs.follow", String(value)); } catch { /* Layout still works without storage. */ }
  }, []);
  const select = useCallback((pageSlug: string, blockId?: string, historyMode: DocsHistoryMode = "push") => {
    setSelection({ slug: pageSlug, blockId, pathname: window.location.pathname });
    setOpen(true);
    const url = new URL(window.location.href);
    url.searchParams.set("docs", pageSlug);
    if (blockId) url.searchParams.set("docsBlock", blockId);
    else url.searchParams.delete("docsBlock");
    if (historyMode === "replace") window.history.replaceState(null, "", url);
    else window.history.pushState(null, "", url);
  }, [setOpen]);
  useEffect(() => {
    /** Restore a direct passage link or the user's previous layout. */
    function restore(event?: PopStateEvent) {
      const url = new URL(window.location.href);
      const selected = url.searchParams.get("docs") ?? "";
      if (url.searchParams.has("docs")) {
        let hash = "";
        try { hash = decodeURIComponent(url.hash.slice(1)); } catch { /* Ignore malformed legacy anchors. */ }
        const blockId = selected ? url.searchParams.get("docsBlock") || hash || undefined : undefined;
        setSelection((previous) => previous.slug === selected && previous.blockId === blockId && previous.pathname === url.pathname ? previous : { slug: selected, blockId, pathname: url.pathname });
        updateOpen(true);
      } else if (event?.type === "popstate") {
        setSelection({ slug: "", blockId: undefined, pathname: url.pathname });
        updateOpen(preference("ge.docs.open"));
      } else if (!initialized.current) updateOpen(preference("ge.docs.open"));
      if (!initialized.current) updateFollow(preference("ge.docs.follow"));
      initialized.current = true;
    }
    restore();
    window.addEventListener("popstate", restore);
    return () => window.removeEventListener("popstate", restore);
  }, [pathname, query]);
  useEffect(() => {
    if (!open || !follow) return;
    /** Follow declared targets without canceling the app's ordinary interactions. */
    function followTarget(event: MouseEvent | FocusEvent) {
      const element = event.target instanceof Element ? event.target.closest<HTMLElement>("[data-docs-target]") : null;
      const key = element?.dataset.docsTarget;
      const target = DOCS_TARGETS.find((item) => item.key === key);
      if (!target) return;
      setSelection({ slug: target.slug, blockId: undefined, pathname: window.location.pathname });
      window.dispatchEvent(new CustomEvent("ge:docs-target", { detail: key }));
    }
    document.addEventListener("click", followTarget);
    document.addEventListener("focusin", followTarget);
    return () => {
      document.removeEventListener("click", followTarget);
      document.removeEventListener("focusin", followTarget);
    };
  }, [open, follow]);
  useEffect(() => {
    if (!pendingTarget) return;
    /** Reveal registered elements when React mounts them, without polling the page. */
    function reveal() {
      const node = document.querySelector<HTMLElement>(`[data-docs-target="${pendingTarget}"]`);
      if (!node) return;
      node.scrollIntoView({ block: "center", behavior: "smooth" });
      node.focus({ preventScroll: true });
      node.animate?.([{ outline: "3px solid var(--accent)" }, { outline: "3px solid transparent" }], { duration: 1800 });
      setPendingTarget(undefined);
    }
    reveal();
    const observer = new MutationObserver(reveal);
    observer.observe(document.body, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [pendingTarget, pathname]);
  const showInApp = useCallback((key: string) => {
    const target = DOCS_TARGETS.find((item) => item.key === key);
    if (!target) return;
    if (window.matchMedia?.(DOCS_MODAL_QUERY).matches) setOpen(false);
    const mounted = document.querySelector<HTMLElement>(`[data-docs-target="${key}"]`);
    if (mounted) { setAppNotice(undefined); setPendingTarget(key); }
    else {
      // Context-dependent run controls need an accessible benchmark selected by the reader.
      setAppNotice(key.startsWith("run-") ? "Choose a benchmark and open its run setup to see this control." : undefined);
      const page = docsRouteTarget(target.href);
      setPendingTarget(page?.key || key);
      router.push(target.href);
    }
  }, [router, setOpen]);
  const selectedSlug = selection.slug || undefined;
  const contextTarget = selection.slug && (!follow || selection.pathname === pathname) ? undefined : docsRouteTarget(pathname)?.key;
  const value = useMemo(() => ({ contextTarget, open, setOpen, slug, selectedSlug, blockId: selection.blockId, select, follow, setFollow, showInApp, appNotice }), [contextTarget, open, setOpen, slug, selectedSlug, selection.blockId, select, follow, setFollow, showInApp, appNotice]);
  return <DocsContext.Provider value={value}>{children}</DocsContext.Provider>;
}

/** Access the documentation state shared by the app shell and its reader. */
export function useDocs(): DocsState {
  const value = useContext(DocsContext);
  if (!value) throw new Error("Docs must render inside DocsProvider");
  return value;
}
