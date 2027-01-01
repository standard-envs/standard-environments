"use client";

import dynamic from "next/dynamic";
import { useEffect, useRef, useSyncExternalStore, type ReactNode } from "react";
import { PaneResizer, usePaneShare } from "@/components/pane-resizer";
import { DOCS_MODAL_QUERY, useDocs } from "@/lib/docs-context";
import { docsRouteTarget } from "@/lib/docs-targets";
import { trapTab } from "@/lib/modal-focus";
import { usePathname } from "next/navigation";
import surface from "./docs-surface.module.css";

const Reader = dynamic(/** Load the documentation reader on demand. */ () => import("./docs-reader").then(/** Select the loaded reader component. */ (module) => module.DocsReader), { ssr: false, loading: /** Show the reader loading state. */ () => <p className="p-4">Loading documentation…</p> });
const FLOORS = { left: 480, right: 360 };
/** Watch the breakpoint that turns the reader into a modal on narrow screens. */
function subscribeWidth(changed: () => void) {
  if (!window.matchMedia) return /** Return a no-op cleanup when media queries are unavailable. */ () => {};
  const media = window.matchMedia(DOCS_MODAL_QUERY);
  media.addEventListener("change", changed);
  return /** Remove the registered event listener. */ () => media.removeEventListener("change", changed);
}
/** The browser's modal breakpoint; the server starts with the desktop layout. */
function narrowSnapshot() { return window.matchMedia?.(DOCS_MODAL_QUERY).matches ?? false; }
/** A deterministic server-side layout snapshot. */
function serverSnapshot() { return false; }

/** Share the modal breakpoint with the shell's background controls. */
export function useDocsNarrow() { return useSyncExternalStore(subscribeWidth, narrowSnapshot, serverSnapshot); }

/** Identify editor routes where the reader dock must stay hidden. */
export function isDocsEditorRoute(pathname: string) { return pathname.startsWith("/docs/") && pathname.endsWith("/edit"); }

/** Return focus to a visible docs trigger, falling back to the user profile or mobile nav trigger. */
function restoreDocsFocus(): void {
  let fallback: HTMLElement | null = null;
  for (const selector of ["[data-docs-trigger]", "[data-user-menu-trigger]", "[data-mobile-nav-trigger]"]) {
    for (const node of document.querySelectorAll<HTMLElement>(selector)) {
      fallback ??= node;
      if (!node.closest("[hidden]") && getComputedStyle(node).display !== "none" && node.getClientRects().length > 0) { node.focus(); return; }
    }
  }
  fallback?.focus();
}

/** A persistent app pane and a lazy right-side reader with independent scroll ownership. */
export function DocsDock({ children }: { children: ReactNode }) {
  const docs = useDocs();
  const pathname = usePathname();
  const route = docsRouteTarget(pathname);
  // Exact contextual targets belong to the page, which can mount after the workspace.
  const workspaceTarget = route && "hostExactPaths" in route ? undefined : route?.key;
  const row = useRef<HTMLDivElement>(null);
  const panel = useRef<HTMLElement>(null);
  const narrow = useDocsNarrow();
  const restoreFocus = useRef(false);
  const { share, setShare, style } = usePaneShare("ge.docs.right.width", FLOORS);
  const editing = isDocsEditorRoute(pathname);
  const visible = docs.open && !editing;
  const modal = narrow;
  useEffect(/** Manage focus when the documentation dock opens or closes. */ () => {
    if (visible && modal) panel.current?.focus();
    else if (!visible && restoreFocus.current) { restoreFocus.current = false; restoreDocsFocus(); }
  }, [visible, modal]);
  /** Dismiss the reader and put keyboard focus back on a persistent shell trigger. */
  function close() {
    restoreFocus.current = true;
    docs.setOpen(false);
  }
  return (
    <div ref={row} className={`h-full min-h-0 min-w-0 ${visible && !modal ? "xl:grid" : ""}`} style={{ ...style, gridTemplateColumns: visible && !modal ? "minmax(var(--pane-floor-left),var(--pane-left,60%)) 1px minmax(var(--pane-floor-right),1fr)" : undefined }}>
      <div key="workspace" className="flex h-full min-h-0 min-w-0 flex-col overflow-clip" data-docs-workspace data-docs-target={workspaceTarget} tabIndex={-1} inert={visible && modal ? true : undefined}>
        {!visible && docs.appNotice && <p role="status" className="shrink-0 border-b border-border bg-panel p-3 text-sm text-muted">{docs.appNotice}</p>}
        <div className="min-h-0 min-w-0 flex-1 overflow-clip">{children}</div>
      </div>
      {visible && !modal && <PaneResizer key="docs-divider" rowRef={row} share={share} onShare={setShare} label="Resize documentation and app" floors={FLOORS} />}
      <aside ref={panel} hidden={!visible} role={modal ? "dialog" : "complementary"} aria-modal={modal || undefined} aria-label="Documentation" tabIndex={-1} data-theme="light"
        className={`${!visible ? "hidden" : modal ? "fixed inset-0 z-50 flex flex-col bg-bg" : "flex h-full min-h-0 flex-col min-w-0 overflow-clip border-l border-border bg-bg"} ${surface.docsSurface}`}
        onKeyDown={/** Close on Escape or trap focus inside the modal. */ (event) => { if (event.key === "Escape") { event.stopPropagation(); close(); } else if (modal) trapTab(event, panel.current); }}>
        {visible && <>
          <div className={`${surface.toolbar} flex shrink-0 flex-wrap items-center gap-2 border-b border-border p-2 text-xs`}>
            <strong className="mr-auto">Documentation</strong>
            <label className="flex items-center gap-2"><input type="checkbox" checked={docs.follow} onChange={/** Update the follow setting. */ (event) => docs.setFollow(event.target.checked)} />Scroll to selection</label>
            <button type="button" aria-label="Close documentation" onClick={close}>Close</button>
          </div>
          {docs.appNotice && <p role="status" className="border-b border-border p-3 text-sm text-muted">{docs.appNotice}</p>}
          <div data-docs-scroll className="min-h-0 flex-1 overflow-y-auto"><Reader slug={docs.selectedSlug} /></div>
        </>}
      </aside>
    </div>
  );
}
