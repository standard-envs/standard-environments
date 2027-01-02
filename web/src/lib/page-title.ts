"use client";

import { useEffect } from "react";

import { SITE_NAME } from "./site";

/** Build a browser tab title matching the `(app)` layout template separator. */
export function formatPageTitle(label: string): string {
  const trimmed = label.trim();
  return trimmed ? `${trimmed} — ${SITE_NAME}` : SITE_NAME;
}

/** Sync `document.title` when a client route or section label changes. */
export function useDocumentTitle(label: string | null | undefined): void {
  useEffect(/** Apply the formatted title whenever the resolved label changes. */ () => {
    if (!label || !label.trim()) return;
    document.title = formatPageTitle(label);
  }, [label]);
}
