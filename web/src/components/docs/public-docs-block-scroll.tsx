"use client";

import { useEffect } from "react";

/** Scroll the requested `?docsBlock=` target into view on initial public guide render. */
export function PublicDocsBlockScroll({ blockId }: { blockId?: string }) {
  useEffect(/** Locate the deep-linked block when no URL fragment takes precedence. */ () => {
    if (!blockId || window.location.hash) return;
    document.getElementById(blockId)?.scrollIntoView({ block: "start" });
  }, [blockId]);
  return null;
}
