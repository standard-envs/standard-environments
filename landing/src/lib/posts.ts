// The one place that decides which posts a build shows (R2, R4) and checks their registry names (R3).
import { getCollection, type CollectionEntry } from "astro:content";

export type Entry = CollectionEntry<"articles"> | CollectionEntry<"notes">;

export interface Post {
  kind: "article" | "note";
  id: string;
  href: string;
  entry: Entry;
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
    href: kind === "article" ? `/blog/${entry.id}/` : `/blog/notes/${entry.id}/`,
    entry,
    minutes: Math.max(1, Math.ceil(words / WORDS_PER_MINUTE)),
    updated: latest,
  };
}

/** Every post this build shows, newest first: drafts and published posts, plus hidden ones under `astro dev`. */
export async function visiblePosts(): Promise<Post[]> {
  const entries: Entry[] = [...(await getCollection("articles")), ...(await getCollection("notes"))];
  await checkReferences(entries);
  return entries
    .filter((e) => e.data.status !== "hidden" || import.meta.env.DEV)
    .map(toPost)
    .sort((a, b) => b.entry.data.published.getTime() - a.entry.data.published.getTime());
}
