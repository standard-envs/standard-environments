// Static build of the public site: the landing page and the blog.
import { mkdir, readdir, writeFile } from "node:fs/promises";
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

export default defineConfig({
  site: SITE_ORIGIN,
  output: "static",
  // Tests build each fixture case with its own cache so content stores never mix.
  cacheDir: process.env.GE_ASTRO_CACHE ?? "./node_modules/.astro",
  // Drafts are built but private, so the sitemap leaves them out.
  integrations: [mdx(), sitemap({ filter: (page) => !new URL(page).pathname.startsWith("/blog/drafts/") }), reviewAssets],
  markdown: {
    shikiConfig: {
      themes: { light: "github-light", dark: "github-dark" },
      defaultColor: false,
    },
  },
});
