// @vitest-environment node
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, expect, it, vi } from "vitest";
vi.mock("@/components/providers", () => ({ Providers: () => null }));
vi.mock("@/components/analytics-consent", () => ({ AnalyticsConsentProvider: ({ settings }: { settings: { gtmId: string | null } }) => `container: ${settings.gtmId}` }));
import RootLayout, { dynamic, generateMetadata } from "./layout";

afterEach(() => { vi.unstubAllEnvs(); });

it("names the product in the browser tab", () => {
  expect(generateMetadata().title).toBe("Standard Environments");
});

it("resolves link-preview images against the deployment's own origin", () => {
  vi.stubEnv("GE_ENVIRONMENT_NAME", "production");
  vi.stubEnv("GE_WEB_ORIGIN", "https://ge.example");
  vi.stubEnv("GE_API_INTERNAL_URL", "https://api.ge.example");
  expect(String(generateMetadata().metadataBase)).toBe("https://ge.example/");
});

it("renders every page per request, so no page keeps the build's origin", () => {
  expect(dynamic).toBe("force-dynamic");
});

it("reads the analytics key from the running server, and has none unless one is set", () => {
  /** Render the whole document as the server does. */
  const html = () => renderToStaticMarkup(<RootLayout>page</RootLayout>);
  vi.stubEnv("GE_WEB_GTM_ID", " ");
  expect(html()).toContain("container: null");
  vi.stubEnv("GE_WEB_GTM_ID", "GTM-TEST");
  expect(html()).toContain("container: GTM-TEST");
});
