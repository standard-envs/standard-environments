// @vitest-environment node
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";

const readDocsPublicSpy = vi.fn();

vi.mock("node:fs", async (importOriginal) => {
  const actual = await importOriginal<typeof import("node:fs")>();
  return {
    ...actual,
    /** Count reads of `docs_public.json` while delegating to the real filesystem. */
    readFileSync: (...args: Parameters<typeof actual.readFileSync>) => {
      if (String(args[0]).endsWith("docs_public.json")) readDocsPublicSpy(String(args[0]));
      return actual.readFileSync(...args);
    },
  };
});

vi.mock("next/navigation", /** Capture server redirects as thrown sentinel errors. */ () => ({
  redirect: vi.fn(/** Throw the redirect destination for route assertions. */ (url: string) => {
    throw new Error(`redirect:${url}`);
  }),
  usePathname: vi.fn(/** Report a public docs path for consent provider tests. */ () => "/docs"),
}));

import { AnalyticsConsentProvider } from "@/components/analytics-consent";
import { loadPublicDocsCatalog, loadPublicDocsEntries } from "@/lib/public-docs";
import PublicDocsLayout from "./layout";
import PublicDocsIndexPage, { generateMetadata as indexMetadata } from "./page";
import PublicGuidePage, { generateMetadata as guideMetadata } from "./[slug]/page";

afterEach(/** Restore stubbed environment variables after each test. */ () => {
  vi.unstubAllEnvs();
});

describe("public /docs SSR routes", /** Verify public SSR rendering, metadata, redirects, and import boundaries. */ () => {
  it("renders the /docs index with Quickstart first, all 30 guides, and canonical metadata", /** Check index ordering, links, and head metadata. */ () => {
    vi.stubEnv("GE_ENVIRONMENT_NAME", "production");
    vi.stubEnv("GE_WEB_ORIGIN", "https://dev.standardenvs.com");
    vi.stubEnv("GE_API_INTERNAL_URL", "https://api.dev.standardenvs.com");

    const meta = indexMetadata();
    expect(meta.alternates?.canonical).toBe("https://dev.standardenvs.com/docs");
    expect(meta.title).toContain("Documentation");
    expect(meta.description).toBeTruthy();
    expect(meta.openGraph?.url).toBe("https://dev.standardenvs.com/docs");

    const html = renderToStaticMarkup(PublicDocsIndexPage());
    expect(html).toContain('href="/docs/quickstart"');
    expect(html).toContain('href="/docs/billing"');
    expect(html).toContain('href="/tasks?docs="');
    expect(html).not.toContain("settings-admin");
    expect(html.indexOf("Start here")).toBeGreaterThan(-1);
    expect(html.indexOf("Start here")).toBeLessThan(html.indexOf("All guides (30)"));
    expect(html).toContain("text-balance");
    expect(html).toContain("text-pretty");
    expect(html).toMatch(/<a[^>]*rounded-full[^>]*>Read Quickstart<\/a>/);
  });

  it("renders public layout navigation for all 30 guides, data-public-guide, and AnalyticsChoicesButton when analytics are configured", /** Check layout sidebar, data-public-guide marker, consent button, and full-load app link. */ () => {
    const html = renderToStaticMarkup(PublicDocsLayout({ children: "Body" }));
    expect(html).toContain('data-public-guide=""');
    expect(html).toContain("Browse all 30 guides");
    expect(html).toContain('href="/docs/quickstart"');
    expect(html).not.toContain("Quickstart (setup)");
    expect(html).toMatch(/<a[^>]*rounded-full[^>]*>Open in the app<\/a>/);
    expect(html).toContain('href="/docs/billing"');
    expect(html).toContain('href="/tasks?docs="');
    expect(html).not.toContain("settings-admin");
    expect(html).not.toContain("Analytics choices");
    const footer = html.match(/<footer\b[^>]*>([\s\S]*?)<\/footer>/)?.[1];
    expect(footer).toMatch(/<a href="https:\/\/standardenvs\.com\/terms\/"[^>]*>Terms<\/a>/);
    expect(footer).toMatch(/<a href="https:\/\/standardenvs\.com\/privacy\/"[^>]*>Privacy<\/a>/);

    const enabledHtml = renderToStaticMarkup(
      <AnalyticsConsentProvider settings={{ gtmId: "GTM-TEST123", posthogKey: null }}>
        {PublicDocsLayout({ children: "Body" })}
      </AnalyticsConsentProvider>,
    );
    expect(enabledHtml).toContain("Analytics choices");
  });

  it("renders public guides with canonical OG tags, ?docsBlock= preservation, plain unlisted links, and no video blocks", /** Check SSR output across quickstart, credentials, and benchmarks. */ async () => {
    vi.stubEnv("GE_ENVIRONMENT_NAME", "production");
    vi.stubEnv("GE_WEB_ORIGIN", "https://dev.standardenvs.com");
    vi.stubEnv("GE_API_INTERNAL_URL", "https://api.dev.standardenvs.com");

    const meta = await guideMetadata({ params: Promise.resolve({ slug: "quickstart" }) });
    expect(meta.alternates?.canonical).toBe("https://dev.standardenvs.com/docs/quickstart");
    expect(meta.openGraph?.url).toBe("https://dev.standardenvs.com/docs/quickstart");
    expect(String(meta.title)).toContain("Quickstart");
    expect(meta.description).toBeTruthy();

    const credentialsHtml = renderToStaticMarkup(
      await PublicGuidePage({
        params: Promise.resolve({ slug: "credentials" }),
        searchParams: Promise.resolve({ docsBlock: "credentials-databases" }),
      }),
    );
    expect(credentialsHtml).toContain("Admin sections");
    expect(credentialsHtml).not.toContain("/docs/settings-admin");
    expect(credentialsHtml).toContain('href="/tasks?docs=credentials&amp;docsBlock=credentials-databases"');
    expect(credentialsHtml).toContain('id="credentials-databases"');

    const benchmarksHtml = renderToStaticMarkup(
      await PublicGuidePage({ params: Promise.resolve({ slug: "benchmarks" }) }),
    );
    expect(benchmarksHtml).not.toContain("<video");
    expect(benchmarksHtml).not.toContain("benchmarks-start-a-campaign-video");
    expect(benchmarksHtml).toContain('href="/tasks?docs=benchmarks"');
  });

  it("redirects settings-admin, hosted guides, and unknown slugs identically into the app while preserving docsBlock", /** Verify unlisted slugs never render or disclose existence. */ async () => {
    for (const slug of ["settings-admin", "settings-people-usage", "nonexistent-slug"]) {
      expect(await guideMetadata({ params: Promise.resolve({ slug }) })).toEqual({});
      await expect(
        PublicGuidePage({ params: Promise.resolve({ slug }) }),
      ).rejects.toThrow(`redirect:/tasks?docs=${slug}`);
    }

    await expect(
      PublicGuidePage({
        params: Promise.resolve({ slug: "settings-admin" }),
        searchParams: Promise.resolve({ docsBlock: "section one" }),
      }),
    ).rejects.toThrow("redirect:/tasks?docs=settings-admin&docsBlock=section+one");
  });

  it("caches the bundled catalog and entries once per process with zero disk reads on subsequent valid and nonexistent requests", /** Verify once-per-process frozen caching prevents per-request sync disk reads across routes and unknown slugs. */ async () => {
    const firstCatalog = loadPublicDocsCatalog();
    const firstEntries = loadPublicDocsEntries();
    expect(Object.isFrozen(firstCatalog)).toBe(true);
    expect(Object.isFrozen(firstCatalog.guides)).toBe(true);
    expect(Object.isFrozen(firstCatalog.guides[0])).toBe(true);
    expect(Object.isFrozen(firstCatalog.guides[0]!.blocks)).toBe(true);
    expect(Object.isFrozen(firstEntries)).toBe(true);
    expect(Object.isFrozen(firstEntries[0])).toBe(true);

    readDocsPublicSpy.mockClear();
    renderToStaticMarkup(
      <PublicDocsLayout>
        <PublicDocsIndexPage />
      </PublicDocsLayout>,
    );
    await guideMetadata({ params: Promise.resolve({ slug: "quickstart" }) });
    await PublicGuidePage({ params: Promise.resolve({ slug: "quickstart" }) });
    for (const slug of ["nonexistent-cache-bust-1", "nonexistent-cache-bust-2", "../settings-admin"]) {
      expect(await guideMetadata({ params: Promise.resolve({ slug }) })).toEqual({});
      await expect(PublicGuidePage({ params: Promise.resolve({ slug }) })).rejects.toThrow("redirect:/tasks?docs=");
    }
    expect(loadPublicDocsEntries()).toBe(firstEntries);
    expect(loadPublicDocsCatalog()).toBe(firstCatalog);
    expect(readDocsPublicSpy).toHaveBeenCalledTimes(0);
  });

  it("enforces static import boundaries on all public docs modules", /** Prove public docs never import identity, discussion, proposal, or API client modules. */ () => {
    const publicFiles = [
      "src/app/docs/layout.tsx",
      "src/app/docs/page.tsx",
      "src/app/docs/[slug]/page.tsx",
      "src/components/docs/public-docs-block-scroll.tsx",
      "src/components/docs/docs-blocks.tsx",
      "src/components/docs/docs-table-extension.tsx",
      "src/lib/public-docs.ts",
      "src/lib/docs-block-types.ts",
    ];
    const forbidden = [
      "@/lib/identity",
      "@/lib/auth-session",
      "@/lib/docs-context",
      "@/data/docs-client",
      "@/data/client",
      "docs-reader",
      "docs-discussion",
      "docs-feedback",
      "docs-discussions-client",
      "next/link",
    ];

    for (const rel of publicFiles) {
      const source = readFileSync(resolve(process.cwd(), rel), "utf8");
      for (const specifier of forbidden) {
        expect(source, `${rel} must not import ${specifier}`).not.toContain(specifier);
      }
      if (rel !== "src/components/docs/docs-table-extension.tsx") {
        expect(source, `${rel} must not import docs-table-extension`).not.toContain("docs-table-extension");
      }
    }
  });

  it("renders public Billing link and static Sandboxes Sizes table without fetching", /** Verify public SSR cross-link and zero runtime requests. */ async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(/** Fail if public SSR issues any fetch. */ () => {
      throw new Error("unexpected fetch during public docs SSR");
    });
    const billingHtml = renderToStaticMarkup(await PublicGuidePage({ params: Promise.resolve({ slug: "billing" }) }));
    expect(billingHtml).toContain('href="/docs/sandboxes?docsBlock=sandboxes-sizes-table"');
    const sandboxesHtml = renderToStaticMarkup(await PublicGuidePage({ params: Promise.resolve({ slug: "sandboxes" }) }));
    expect(sandboxesHtml).toContain('id="sandboxes-sizes-table"');
    for (const size of ["micro", "small", "medium", "large", "xl"]) {
      expect(sandboxesHtml).toContain(size);
    }
    expect(fetchSpy).not.toHaveBeenCalled();
    fetchSpy.mockRestore();
  });
});
