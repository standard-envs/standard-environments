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
    expect(html).toContain('href="/benchmarks?docs="');
    expect(html).not.toContain("settings-admin");
    expect(html.indexOf("Start here")).toBeGreaterThan(-1);
    expect(html.indexOf("Start here")).toBeLessThan(html.indexOf("All guides (30)"));
  });

  it("renders public layout navigation for all 30 guides, data-public-guide, and AnalyticsChoicesButton when analytics are configured", /** Check layout sidebar, data-public-guide marker, consent button, and full-load app link. */ () => {
    const html = renderToStaticMarkup(PublicDocsLayout({ children: "Body" }));
    expect(html).toContain('data-public-guide=""');
    expect(html).toContain("Browse all 30 guides");
    expect(html).toContain('href="/docs/quickstart"');
    expect(html).toContain('href="/docs/billing"');
    expect(html).toContain('href="/benchmarks?docs="');
    expect(html).not.toContain("settings-admin");
    expect(html).not.toContain("Analytics choices");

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
    expect(credentialsHtml).toContain('href="/benchmarks?docs=credentials&amp;docsBlock=credentials-databases"');
    expect(credentialsHtml).toContain('id="credentials-databases"');

    const benchmarksHtml = renderToStaticMarkup(
      await PublicGuidePage({ params: Promise.resolve({ slug: "benchmarks" }) }),
    );
    expect(benchmarksHtml).not.toContain("<video");
    expect(benchmarksHtml).not.toContain("benchmarks-start-a-campaign-video");
    expect(benchmarksHtml).toContain('href="/benchmarks?docs=benchmarks"');
  });

  it("redirects settings-admin, hosted guides, and unknown slugs identically into the app while preserving docsBlock", /** Verify unlisted slugs never render or disclose existence. */ async () => {
    for (const slug of ["settings-admin", "settings-people-usage", "nonexistent-slug"]) {
      expect(await guideMetadata({ params: Promise.resolve({ slug }) })).toEqual({});
      await expect(
        PublicGuidePage({ params: Promise.resolve({ slug }) }),
      ).rejects.toThrow(`redirect:/benchmarks?docs=${slug}`);
    }

    await expect(
      PublicGuidePage({
        params: Promise.resolve({ slug: "settings-admin" }),
        searchParams: Promise.resolve({ docsBlock: "section one" }),
      }),
    ).rejects.toThrow("redirect:/benchmarks?docs=settings-admin&docsBlock=section+one");
  });

  it("loads the public docs catalog once inside PublicGuidePage, skips disk reads on malformed slugs, and wires routes through React cache()", /** Verify single-page load count, malformed-slug early exit, and route wiring to the React cache() helper. */ async () => {
    readDocsPublicSpy.mockClear();
    await PublicGuidePage({ params: Promise.resolve({ slug: "quickstart" }) });
    expect(readDocsPublicSpy).toHaveBeenCalledTimes(1);

    readDocsPublicSpy.mockClear();
    await expect(
      PublicGuidePage({ params: Promise.resolve({ slug: "../settings-admin" }) }),
    ).rejects.toThrow("redirect:/benchmarks?docs=..%2Fsettings-admin");
    expect(readDocsPublicSpy).toHaveBeenCalledTimes(0);

    for (const rel of ["src/app/docs/layout.tsx", "src/app/docs/page.tsx", "src/app/docs/[slug]/page.tsx"]) {
      const source = readFileSync(resolve(process.cwd(), rel), "utf8");
      expect(source, `${rel} should use request-catalog`).toContain("request-catalog");
      expect(source, `${rel} should not call loadPublicDocsCatalog directly`).not.toContain("loadPublicDocsCatalog");
    }
    const helperSource = readFileSync(resolve(process.cwd(), "src/app/docs/request-catalog.ts"), "utf8");
    expect(helperSource).toContain('import { cache } from "react"');
    expect(helperSource).toContain("cache(");
  });

  it("enforces static import boundaries on all public docs modules", /** Prove public docs never import identity, discussion, proposal, or API client modules. */ () => {
    const publicFiles = [
      "src/app/docs/layout.tsx",
      "src/app/docs/page.tsx",
      "src/app/docs/[slug]/page.tsx",
      "src/app/docs/request-catalog.ts",
      "src/components/docs/public-docs-block-scroll.tsx",
      "src/components/docs/docs-blocks.tsx",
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
    }
  });
});
