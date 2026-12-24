"use client";

import { useEffect } from "react";

/** Ask *question* before *dirty* text is left: by a reload, a closed tab or a link out of the page.
 * *onLeave* runs when a link takes the reader away. */
export function useLeaveGuard(dirty: boolean, question: string, onLeave?: () => void) {
  useEffect(/** Guard unsaved text during navigation. */ () => {
    if (!dirty && !onLeave) return;
    /** Ask the browser to protect unsaved text on refresh or close. */
    function unload(event: BeforeUnloadEvent) { event.preventDefault(); event.returnValue = ""; }
    /** Keep app links from silently discarding unsaved edits. */
    function navigate(event: MouseEvent) {
      const anchor = (event.target as Element).closest?.("a[href]") as HTMLAnchorElement | null;
      if (!anchor || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || anchor.hasAttribute("download") || (anchor.target && anchor.target !== "_self") || anchor.getAttribute("href")?.startsWith("#")) return;
      const destination = new URL(anchor.href, window.location.href);
      if (destination.protocol !== "http:" && destination.protocol !== "https:") return;
      if (destination.origin === window.location.origin && destination.pathname === window.location.pathname && destination.search === window.location.search) return;
      if (dirty && !window.confirm(question)) { event.preventDefault(); event.stopPropagation(); return; }
      onLeave?.();
    }
    if (dirty) window.addEventListener("beforeunload", unload);
    document.addEventListener("click", navigate, true);
    return /** Remove the registered event listener. */ () => { window.removeEventListener("beforeunload", unload); document.removeEventListener("click", navigate, true); };
  }, [dirty, question, onLeave]);
}
