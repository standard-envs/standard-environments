// The RSS feed at /blog/rss.xml, built only when at least one post is public (KTD11, R13).
import rss from "@astrojs/rss";
import type { APIContext } from "astro";
import { SITE_NAME } from "../../lib/brand";
import { hasPublicBlog, visiblePosts } from "../../lib/posts";

/** Emits rss.xml when there is something to list, and nothing otherwise. */
export async function getStaticPaths() {
  return (await hasPublicBlog()) ? [{ params: { feed: "rss" } }] : [];
}

/** Lists every public post with its canonical link. */
export async function GET(context: APIContext) {
  const posts = await visiblePosts();
  return rss({
    title: SITE_NAME,
    description: `Research notes and experiments from ${SITE_NAME}.`,
    site: context.site!,
    items: posts.map((p) => ({
      title: p.entry.data.title,
      description: p.entry.data.dek,
      pubDate: p.date,
      link: new URL(p.href, context.site).href,
    })),
  });
}
