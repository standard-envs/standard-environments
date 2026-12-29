import type { MetadataRoute } from "next";

import { authConfiguration } from "@/lib/auth-config";

export const dynamic = "force-dynamic";

/** Let crawlers read the indexing directives on each response. */
export default function robots(): MetadataRoute.Robots {
  return {
    rules: { userAgent: "*", allow: "/" },
    sitemap: `${authConfiguration().origin}/sitemap.xml`,
  };
}
