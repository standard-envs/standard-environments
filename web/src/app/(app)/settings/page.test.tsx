import { afterEach, expect, it, vi } from "vitest";

import SettingsPage from "./page";

vi.mock("./settings-surface", () => ({ SettingsSurface: () => null }));

afterEach(() => vi.unstubAllEnvs());

it.each([
  ["https://app.standardenvs.com", true],
  ["https://dev.standardenvs.com", false],
  ["http://localhost:3185", false],
])("uses the configured app origin %s for sign-up copy", async (origin, openSignUp) => {
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
  vi.stubEnv("GE_WEB_ORIGIN", origin);
  const page = await SettingsPage({ searchParams: Promise.resolve({ section: "people" }) });
  expect(page.props).toMatchObject({ section: "people", openSignUp });
});
