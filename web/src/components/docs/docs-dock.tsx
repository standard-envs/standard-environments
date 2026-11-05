"use client";

import dynamic from "next/dynamic";
import { useEffect, useRef, useSyncExternalStore, type ReactNode } from "react";
import { PaneResizer, usePaneShare } from "@/components/pane-resizer";
import { useDocs } from "@/lib/docs-context";
import { docsRouteTarget } from "@/lib/docs-targets";
import { trapTab } from "@/lib/modal-focus";
import { usePathname } from "next/navigation";

const Reader = dynamic(() => import("./docs-reader").then((module) => module.DocsReader), { ssr: false, loading: () => <p className="p-4">Loading documentation…</p> });
const FLOORS = { left: 360, right: 480 };
/** Watch the breakpoint that turns the reader into a modal on narrow screens. */
function subscribeWidth(changed: () => void) {
  if (!window.matchMedia) return () => {};
  const media = window.matchMedia("(max-width: 1023px)");
  media.addEventListener("change", changed);
  return () => media.removeEventListener("change", changed);
}
/** The browser's modal breakpoint; the server starts with the desktop layout. */
function narrowSnapshot() { return window.matchMedia?.("(max-width: 1023px)").matches ?? false; }
/** A deterministic server-side layout snapshot. */
function serverSnapshot() { return false; }

/** A persistent app pane and a lazy reader with independent scroll ownership. */
export function DocsDock({ children }: { children: ReactNode }) {
  const docs = useDocs();
  const pathname = usePathname();
  const row = useRef<HTMLDivElement>(null);
  const panel = useRef<HTMLElement>(null);
  const narrow = useSyncExternalStore(subscribeWidth, narrowSnapshot, serverSnapshot);
  const { share, setShare, style } = usePaneShare("ge.docs.width", FLOORS);
  const isDocsRoute = pathname === "/docs" || pathname.startsWith("/docs/");
  const visible = docs.open && !isDocsRoute;
  const modal = narrow || docs.expanded;
  useEffect(() => {
    if (visible && modal) panel.current?.focus();
  }, [visible, modal]);
  /** Dismiss the reader and put keyboard focus back on its header control. */
  function close() {
    docs.setOpen(false);
    docs.setExpanded(false);
    document.querySelector<HTMLButtonElement>("[data-docs-trigger]")?.focus();
  }
  return (
    <div ref={row} className={`h-full min-h-0 min-w-0 ${visible && !modal ? "lg:grid" : ""}`} style={{ ...style, gridTemplateColumns: visible && !modal ? "minmax(var(--pane-floor-left),var(--pane-left,40%)) 1px minmax(var(--pane-floor-right),1fr)" : undefined }}>
      <aside ref={panel} hidden={!visible} role={modal ? "dialog" : "complementary"} aria-modal={modal || undefined} aria-label="Documentation" tabIndex={-1}
        className={!visible ? "hidden" : modal ? "fixed inset-0 z-50 flex flex-col bg-bg" : "flex h-full min-h-0 flex-col overflow-hidden border-r border-border bg-bg"}
        onKeyDown={(event) => { if (event.key === "Escape") { event.stopPropagation(); close(); } else if (modal) trapTab(event, panel.current); }}>
        {visible && <>
          <div className="flex shrink-0 flex-wrap items-center gap-3 border-b border-border p-3 text-sm">
            <strong className="mr-auto">Documentation</strong>
            <label className="flex items-center gap-2"><input type="checkbox" checked={docs.follow} onChange={(event) => docs.setFollow(event.target.checked)} />Scroll to selection</label>
            <button type="button" onClick={() => docs.setExpanded(!docs.expanded)} className="text-accent">{docs.expanded ? "Dock" : "Expand"}</button>
            <button type="button" aria-label="Close documentation" onClick={close}>Close</button>
          </div>
          {docs.appNotice && <p role="status" className="border-b border-border p-3 text-sm text-muted">{docs.appNotice}</p>}
          <div className="min-h-0 flex-1 overflow-y-auto"><Reader slug={docs.slug} compact /></div>
        </>}
      </aside>
      <div hidden={!visible || modal} className="h-full"><PaneResizer rowRef={row} share={share} onShare={setShare} label="Resize documentation and app" floors={FLOORS} /></div>
      <div className="h-full min-h-0 min-w-0 overflow-hidden" data-docs-target={docsRouteTarget(pathname)?.key} tabIndex={-1} inert={visible && modal ? true : undefined}>{children}</div>
    </div>
  );
}
