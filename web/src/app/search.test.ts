// @vitest-environment node
import { readFileSync } from "node:fs";
import { afterEach, expect, it, vi } from "vitest";

import { GET } from "./llms.txt/route";
import robots from "./robots";
import sitemap from "./sitemap";

afterEach(/** Restore the deployment origin. */ () => vi.unstubAllEnvs());

it("allows crawling so robots can read page directives", /** Check the advertised sitemap at runtime. */ () => {
  vi.stubEnv("GE_WEB_ORIGIN", "https://dev.standardenvs.com");
  expect(robots()).toEqual({
    rules: { userAgent: "*", allow: "/" },
    sitemap: "https://dev.standardenvs.com/sitemap.xml",
  });
});

it("lists the docs index and every opted-in guide at the configured origin", /** Compare URLs to the checked-in public list. */ () => {
  vi.stubEnv("GE_WEB_ORIGIN", "https://docs.example.org");
  const entries: { slug: string }[] = JSON.parse(readFileSync("../services/api/src/ge_api/docs_public.json", "utf8"));
  const urls = sitemap().map(/** Extract one sitemap URL. */ (page) => page.url);
  expect(urls.sort()).toEqual([
    "https://docs.example.org/docs",
    ...entries.map(/** Identify one approved guide. */ ({ slug }) => `https://docs.example.org/docs/${slug}`),
  ].sort());
});

it("permanently redirects llms.txt to the landing site", /** Check the status and absolute destination together. */ () => {
  const response = GET();
  expect(response.status).toBe(308);
  expect(response.headers.get("location")).toBe("https://standardenvs.com/llms.txt");
});
