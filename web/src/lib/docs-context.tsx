"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { usePathname, useSearchParams } from "next/navigation";

type DocsState = {
  open: boolean; setOpen: (value: boolean) => void;
  slug: string; selectedSlug: string | undefined; blockId: string | undefined;
  select: (slug: string, blockId?: string) => void;
};
const DocsContext = createContext<DocsState | null>(null);
export const DOCS_MODAL_QUERY = "(max-width: 1023px)";

/** Supply the reader's persistent visibility and URL-addressable selection. */
export function DocsProvider({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const query = searchParams.toString();
  const [open, updateOpen] = useState(false);
  const initialized = useRef(false);
  const [selection, setSelection] = useState<{ slug: string; blockId?: string }>({ slug: "" });
  const setOpen = useCallback(/** Update the dock visibility preference. */ (value: boolean) => {
    updateOpen(value);
    if (!value) {
      const url = new URL(window.location.href);
      url.searchParams.delete("docs"); url.searchParams.delete("docsBlock");
      window.history.replaceState(null, "", url);
    }
    try { localStorage.setItem("ge.docs.open", String(value)); } catch { /* Visibility still works without storage. */ }
  }, []);
  const select = useCallback(/** Select a guide and write its location to history. */ (slug: string, blockId?: string) => {
    setSelection({ slug, blockId }); setOpen(true);
    const url = new URL(window.location.href);
    if (url.hash && url.searchParams.has("docs") && !url.searchParams.has("docsBlock")) url.hash = "";
    url.searchParams.set("docs", slug);
    if (blockId) url.searchParams.set("docsBlock", blockId);
    else if (url.hash) url.searchParams.set("docsBlock", "");
    else url.searchParams.delete("docsBlock");
    window.history.pushState(null, "", url);
  }, [setOpen]);
  useEffect(/** Restore the selected passage on navigation. */ () => {
    /** Restore a passage or the previously saved dock state. */
    function restore(event?: PopStateEvent) {
      const url = new URL(window.location.href);
      const slug = url.searchParams.get("docs");
      if (slug !== null) {
        let hash = "";
        try { hash = decodeURIComponent(url.hash.slice(1)); } catch { /* Ignore malformed legacy anchors. */ }
        const blockId = url.searchParams.has("docsBlock") ? url.searchParams.get("docsBlock") || undefined : hash || undefined;
        setSelection({ slug, blockId }); updateOpen(true);
      }
      else if (event?.type === "popstate") {
        setSelection({ slug: "" });
        try { updateOpen(localStorage.getItem("ge.docs.open") === "true"); } catch { updateOpen(false); }
      } else if (!initialized.current) {
        try { updateOpen(localStorage.getItem("ge.docs.open") === "true"); } catch { updateOpen(false); }
      } else if (open && selection.slug) {
        url.searchParams.set("docs", selection.slug);
        if (selection.blockId) url.searchParams.set("docsBlock", selection.blockId);
        else if (url.hash) url.searchParams.set("docsBlock", "");
        window.history.replaceState(null, "", url);
      }
      initialized.current = true;
    }
    restore(); window.addEventListener("popstate", restore);
    return /** Remove the registered event listener. */ () => window.removeEventListener("popstate", restore);
  }, [pathname, query, open, selection.slug, selection.blockId]);
  const value = useMemo(/** Expose the current context state and actions. */ () => ({ open, setOpen, slug: selection.slug || "getting-started", selectedSlug: selection.slug || undefined, blockId: selection.blockId, select }), [open, setOpen, selection, select]);
  return <DocsContext.Provider value={value}>{children}</DocsContext.Provider>;
}

/** Access documentation state shared by the shell and reader. */
export function useDocs(): DocsState {
  const value = useContext(DocsContext);
  if (!value) throw new Error("Docs must render inside DocsProvider");
  return value;
}
