import type { MetadataRoute } from "next";

import { authConfiguration } from "@/lib/auth-config";
import { isValidPublicSlug, loadPublicDocsEntries } from "@/lib/public-docs";

export const dynamic = "force-dynamic";

/** Advertise the docs index and the guides available at their canonical paths. */
export default function sitemap(): MetadataRoute.Sitemap {
  const index = `${authConfiguration().origin}/docs`;
  const pages = [{ url: index }];
  for (const { slug } of loadPublicDocsEntries()) {
    if (isValidPublicSlug(slug)) pages.push({ url: `${index}/${slug}` });
  }
  return pages;
}
