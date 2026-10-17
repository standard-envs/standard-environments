// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
vi.mock("@/components/providers", () => ({ Providers: () => null }));
import { generateMetadata } from "./layout";

afterEach(() => { vi.unstubAllEnvs(); });

it("names the product in the browser tab", () => {
  expect(generateMetadata().title).toBe("General Environments");
});

it("resolves link-preview images against the deployment's own origin", () => {
  vi.stubEnv("GE_ENVIRONMENT_NAME", "production");
  vi.stubEnv("GE_WEB_ORIGIN", "https://ge.example");
  vi.stubEnv("GE_API_INTERNAL_URL", "https://api.ge.example");
  expect(String(generateMetadata().metadataBase)).toBe("https://ge.example/");
});
