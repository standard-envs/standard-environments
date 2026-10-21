// Static build of general-environments.ai: the landing page and the blog.
import mdx from "@astrojs/mdx";
import sitemap from "@astrojs/sitemap";
import { defineConfig } from "astro/config";

export default defineConfig({
  site: "https://general-environments.ai",
  output: "static",
  // Tests build each fixture case with its own cache so content stores never mix.
  cacheDir: process.env.GE_ASTRO_CACHE ?? "./node_modules/.astro",
  integrations: [mdx(), sitemap()],
  markdown: {
    shikiConfig: {
      themes: { light: "github-light", dark: "github-dark" },
      defaultColor: false,
    },
  },
});
