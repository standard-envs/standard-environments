// Static build of the public site: the landing page and the blog.
import { copyFile, mkdir, readdir, writeFile } from "node:fs/promises";
import { join, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";
import mdx from "@astrojs/mdx";
import sitemap from "@astrojs/sitemap";
import { defineConfig } from "astro/config";
import { SITE_ORIGIN } from "./src/lib/brand.ts";

/** Writes the build's `/_astro/*` file list where the drafts gate keeps it private; the Worker
 *  copies those files when a draft is shared, so a reviewer's kept copy still loads after a deploy. */
const reviewAssets = {
  name: "review-assets",
  hooks: {
    "astro:build:done": async ({ dir }) => {
      const root = fileURLToPath(new URL("_astro/", dir));
      const entries = await readdir(root, { recursive: true, withFileTypes: true }).catch(() => []);
      const names = entries.filter((e) => e.isFile()).map((e) => `_astro/${relative(root, join(e.parentPath, e.name)).split(sep).join("/")}`);
      await mkdir(new URL("blog/drafts/", dir), { recursive: true });
      await writeFile(new URL("blog/drafts/_review-assets.json", dir), JSON.stringify(names.sort()));
    },
  },
};

/** Copies the sitemap index to `/sitemap.xml`, the address robots.txt names; the sitemap integration writes no `sitemap.xml` itself. */
const sitemapAlias = {
  name: "sitemap-alias",
  hooks: {
    /** Copies the built index once the sitemap integration, listed before this one, has written it. */
    "astro:build:done": async ({ dir }) => {
      // Review findings shown invalid: with no index written, or this hook listed before the sitemap one, copyFile throws
      // ENOENT naming sitemap-index.xml and fails the build, so a build without /sitemap.xml cannot ship. `filenameBase`
      // only renames the `-index.xml` pair, so it cannot write /sitemap.xml.
      await copyFile(new URL("sitemap-index.xml", dir), new URL("sitemap.xml", dir));
    },
  },
};

export default defineConfig({
  site: SITE_ORIGIN,
  output: "static",
  // Tests build each fixture case with its own cache so content stores never mix.
  cacheDir: process.env.GE_ASTRO_CACHE ?? "./node_modules/.astro",
  // Drafts are built but private, so the sitemap leaves them out.
  integrations: [mdx(), sitemap({ filter: (page) => !new URL(page).pathname.startsWith("/blog/drafts/") }), sitemapAlias, reviewAssets],
  markdown: {
    shikiConfig: {
      themes: { light: "github-light", dark: "github-dark" },
      defaultColor: false,
    },
  },
});
