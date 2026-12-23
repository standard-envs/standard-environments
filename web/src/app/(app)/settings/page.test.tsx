import { afterEach, expect, it, vi } from "vitest";

import SettingsPage from "./page";

vi.mock("./settings-surface", () => ({ SettingsSurface: () => null }));

afterEach(() => vi.unstubAllEnvs());

it.each([
  ["true", "https://alias.standardenvs.com", true],
  ["true", "http://localhost:3185", true],
  [undefined, "https://app.standardenvs.com", false],
  ["false", "https://app.standardenvs.com", false],
] as const)("reads sign-up policy from GE_WEB_OPEN_SIGN_UP=%j on origin %s", async (setting, origin, openSignUp) => {
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
  vi.stubEnv("GE_WEB_ORIGIN", origin);
  vi.stubEnv("GE_WEB_OPEN_SIGN_UP", setting);
  const page = await SettingsPage({ searchParams: Promise.resolve({ section: "activity" }) });
  expect(page.props).toMatchObject({ section: "activity", openSignUp });
});
