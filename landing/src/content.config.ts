// Blog collections. GE_BLOG_CONTENT points the build at a test fixture folder instead of src/content.
import { defineCollection, reference } from "astro:content";
import { file, glob } from "astro/loaders";
import { z } from "astro/zod";
import { resolve } from "node:path";

const base = resolve(process.env.GE_BLOG_CONTENT ?? "src/content");

const post = z.object({
  title: z.string(),
  dek: z.string(),
  published: z.coerce.date(),
  status: z.enum(["hidden", "draft", "published"]),
  authors: z.array(reference("authors")).min(1),
  topics: z.array(reference("topics")).default([]),
  series: z.object({ id: reference("series"), part: z.number().int().positive() }).optional(),
  canonical: z.url().optional(),
  syndication: z.array(z.object({ site: z.string(), url: z.url() })).default([]),
  revisions: z.array(z.object({ date: z.coerce.date(), note: z.string() })).default([]),
  reproduce: z.object({ repo: z.url(), commands: z.array(z.string()).default([]) }).optional(),
  // Site path of a committed 1200x630 share image under public/, e.g. /blog/og/<slug>.png (R19).
  ogImage: z.string().startsWith("/").optional(),
});

export const collections = {
  topics: defineCollection({
    loader: file(`${base}/topics.yaml`),
    schema: z.object({ name: z.string(), description: z.string() }),
  }),
  authors: defineCollection({
    loader: file(`${base}/authors.yaml`),
    schema: z.object({ name: z.string(), role: z.string(), links: z.array(z.object({ label: z.string(), url: z.url() })).default([]) }),
  }),
  series: defineCollection({
    loader: file(`${base}/series.yaml`),
    schema: z.object({ title: z.string(), description: z.string() }),
  }),
  articles: defineCollection({
    loader: glob({ pattern: "*/index.{md,mdx}", base: `${base}/articles`, generateId: ({ entry }) => entry.split("/")[0] }),
    schema: post,
  }),
  notes: defineCollection({
    loader: glob({ pattern: "*.{md,mdx}", base: `${base}/notes` }),
    schema: post,
  }),
};
