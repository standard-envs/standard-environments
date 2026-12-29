import { cache } from "react";

import { isValidPublicSlug, loadPublicDocsCatalog, lookupPublicGuide, type PublicDocsCatalog, type PublicDocsGuide } from "@/lib/public-docs";

/** Deduplicate checked-in public guide reads across layout, metadata, and page within one request. */
export const getRequestPublicDocsCatalog = cache(
  /** Load the public guide catalog once per server render request. */
  (): PublicDocsCatalog => loadPublicDocsCatalog(),
);

/** Look up one opted-in guide from the request-scoped catalog, or return null when unlisted. */
export function getRequestPublicGuide(slug: string): PublicDocsGuide | null {
  if (!isValidPublicSlug(slug)) return null;
  return lookupPublicGuide(getRequestPublicDocsCatalog(), slug);
}
