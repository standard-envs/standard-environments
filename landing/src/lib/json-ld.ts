// JSON-LD builders for public pages; callers pass brand values so this module stays pure for Node tests.

/** Site identity fields shared by Organization, WebSite, and BlogPosting nodes. */
export interface SiteIdentity {
  name: string;
  origin: string;
  email: string;
}

/** Author fields included on BlogPosting structured data. */
export interface PostAuthor {
  name: string;
  links: { url: string }[];
}

/** Post metadata included on BlogPosting structured data. */
export interface PostStructuredData {
  title: string;
  dek: string;
  href: string;
  date: Date;
  updated?: Date;
  ogImage?: string;
  authors: PostAuthor[];
}

/** Serializes JSON-LD safely for inline script tags by escaping `<` against `</script>` breakout. */
export function serializeJsonLd(data: unknown): string {
  return JSON.stringify(data).replace(/</g, "\\u003c");
}

/** Returns the Organization node for the public site. */
export function organizationNode(site: SiteIdentity): Record<string, unknown> {
  return {
    "@type": "Organization",
    "@id": `${site.origin}/#organization`,
    name: site.name,
    url: `${site.origin}/`,
    email: site.email,
  };
}

/** Returns the Organization + WebSite graph for the homepage. */
export function homeJsonLd(site: SiteIdentity, description: string): Record<string, unknown> {
  return {
    "@context": "https://schema.org",
    "@graph": [
      organizationNode(site),
      {
        "@type": "WebSite",
        "@id": `${site.origin}/#website`,
        name: site.name,
        url: `${site.origin}/`,
        description,
        publisher: { "@id": `${site.origin}/#organization` },
      },
    ],
  };
}

/** Returns BlogPosting structured data for a published article or lab note. */
export function blogPostingJsonLd(site: SiteIdentity, post: PostStructuredData): Record<string, unknown> {
  const canonicalUrl = new URL(post.href, site.origin).href;
  return {
    "@context": "https://schema.org",
    "@type": "BlogPosting",
    headline: post.title,
    description: post.dek,
    url: canonicalUrl,
    mainEntityOfPage: { "@type": "WebPage", "@id": canonicalUrl },
    datePublished: post.date.toISOString(),
    ...(post.updated ? { dateModified: post.updated.toISOString() } : {}),
    image: new URL(post.ogImage ?? "/assets/og-image.png", site.origin).href,
    author: post.authors.map(/** Maps one author entry to a schema.org Person node. */ (a) => ({
      "@type": "Person",
      name: a.name,
      ...(a.links.length > 0 ? { sameAs: a.links.map(/** Extracts the profile URL. */ (l) => l.url) } : {}),
    })),
    publisher: organizationNode(site),
  };
}
