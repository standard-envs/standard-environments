"use client";

import { useEffect } from "react";

import { SITE_NAME } from "./site";

/** Build a browser tab title matching the `(app)` layout template separator. */
export function formatPageTitle(label: string): string {
  const trimmed = label.trim();
  return trimmed ? `${trimmed} — ${SITE_NAME}` : SITE_NAME;
}

/** Sync `document.title` when a client route or section label changes, falling back when empty. */
export function useDocumentTitle(label: string | null | undefined, fallback?: string): void {
  useEffect(/** Apply the resolved label, or the route's fallback title while loading or after failure. */ () => {
    const resolved = label?.trim() || fallback?.trim();
    if (!resolved) return;
    document.title = formatPageTitle(resolved);
  }, [label, fallback]);
}
