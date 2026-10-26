// The one place that decides which posts are public and which are drafts, and checks their registry names.
import { getCollection, type CollectionEntry } from "astro:content";
import { BUILD_DAY } from "./build-info";

export type Entry = CollectionEntry<"articles"> | CollectionEntry<"notes">;

export interface Post {
  kind: "article" | "note";
  id: string;
  href: string;
  entry: Entry;
  date: Date;
  minutes: number;
  updated: Date | undefined;
}

const WORDS_PER_MINUTE = 230;

/** Throws when a post names a topic, author or series that has no registry row. */
async function checkReferences(entries: Entry[]): Promise<void> {
  const known = {
    topic: new Set((await getCollection("topics")).map((t) => t.id)),
    author: new Set((await getCollection("authors")).map((a) => a.id)),
    series: new Set((await getCollection("series")).map((s) => s.id)),
  };
  for (const entry of entries) {
    const names: [keyof typeof known, string][] = [
      ...entry.data.topics.map((t) => ["topic", t.id] as [keyof typeof known, string]),
      ...entry.data.authors.map((a) => ["author", a.id] as [keyof typeof known, string]),
      ...(entry.data.series ? [["series", entry.data.series.id.id] as [keyof typeof known, string]] : []),
    ];
    for (const [kind, id] of names) {
      if (!known[kind].has(id)) throw new Error(`${entry.filePath ?? entry.id}: unknown ${kind} "${id}"`);
    }
  }
}

/** Builds the page-facing record for one entry. */
function toPost(entry: Entry): Post {
  const kind = entry.collection === "articles" ? "article" : "note";
  const words = (entry.body ?? "").split(/\s+/).filter(Boolean).length;
  const latest = entry.data.revisions.map((r) => r.date).sort((a, b) => b.getTime() - a.getTime())[0];
  return {
    kind,
    id: entry.id,
    href: `${entry.data.status === "draft" ? "/blog/drafts" : "/blog"}${kind === "note" ? "/notes" : ""}/${entry.id}/`,
    entry,
    // A draft shows the day it was built, so a long-running draft never reads as started weeks ago.
    date: entry.data.status === "draft" ? BUILD_DAY : entry.data.published,
    minutes: Math.max(1, Math.ceil(words / WORDS_PER_MINUTE)),
    updated: latest,
  };
}

/** Every post, newest first, after checking its registry names. */
async function allPosts(): Promise<Post[]> {
  const entries: Entry[] = [...(await getCollection("articles")), ...(await getCollection("notes"))];
  await checkReferences(entries);
  return entries.map(toPost).sort((a, b) => b.entry.data.published.getTime() - a.entry.data.published.getTime());
}

/** Published posts, newest first: everything the public blog, feed and sitemap list. */
export async function visiblePosts(): Promise<Post[]> {
  return (await allPosts()).filter((p) => p.entry.data.status === "published");
}

/** Whether anything is published: the public blog, its feed and every link to them exist only then. */
export async function hasPublicBlog(): Promise<boolean> {
  return (await visiblePosts()).length > 0;
}

/** Drafts, newest first, built only under /blog/drafts/, which the Worker serves to admins and devs. */
export async function draftPosts(): Promise<Post[]> {
  return (await allPosts()).filter((p) => p.entry.data.status === "draft");
}

const dateFormat = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });

/** Formats a post date the same way on every page, e.g. "Oct 13, 2026". */
export function formatDate(date: Date): string {
  return dateFormat.format(date);
}

/** The ISO day for a `<time datetime>` attribute. */
export function isoDay(date: Date): string {
  return date.toISOString().slice(0, 10);
}

/** Topic ids that get a page: those `posts` (the published ones) name (R12). */
export function topicsWithPages(posts: Post[]): Set<string> {
  return new Set(posts.flatMap((p) => p.entry.data.topics.map((t) => t.id)));
}

/** Up to three other posts sharing the most topics with `post`, newest first on ties (R10). */
export function relatedPosts(post: Post, posts: Post[]): Post[] {
  const mine = new Set(post.entry.data.topics.map((t) => t.id));
  return posts
    .filter((p) => p.href !== post.href)
    .map((p) => ({ p, shared: p.entry.data.topics.filter((t) => mine.has(t.id)).length }))
    .filter((x) => x.shared > 0)
    .sort((a, b) => b.shared - a.shared)
    .slice(0, 3)
    .map((x) => x.p);
}

/** The visible posts in the same series as `post`, ordered by part (R10). */
export function seriesParts(post: Post, posts: Post[]): Post[] {
  const series = post.entry.data.series;
  if (!series) return [];
  return posts
    .filter((p) => p.entry.data.series?.id.id === series.id.id)
    .sort((a, b) => a.entry.data.series!.part - b.entry.data.series!.part);
}
