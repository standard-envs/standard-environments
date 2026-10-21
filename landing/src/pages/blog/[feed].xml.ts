// The RSS feed at /blog/rss.xml, built only when at least one post is public (KTD11, R13).
import rss from "@astrojs/rss";
import type { APIContext } from "astro";
import { visiblePosts } from "../../lib/posts";

/** Emits rss.xml when there is something to list, and nothing otherwise. */
export async function getStaticPaths() {
  return (await visiblePosts()).length > 0 ? [{ params: { feed: "rss" } }] : [];
}

/** Lists every public post with its canonical link. */
export async function GET(context: APIContext) {
  const posts = await visiblePosts();
  return rss({
    title: "General Environments",
    description: "Research notes and experiments from General Environments.",
    site: context.site!,
    items: posts.map((p) => ({
      title: p.entry.data.status === "draft" ? `${p.entry.data.title} (draft)` : p.entry.data.title,
      description: p.entry.data.dek,
      pubDate: p.entry.data.published,
      link: p.entry.data.canonical ?? new URL(p.href, context.site).href,
    })),
  });
}
