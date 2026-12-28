import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { clearTrackerCookies, consentCookie, onConsentChange, readConsent, trackingAllowed, writeConsent } from "./analytics-consent";

/** Expire every cookie this page can see, so one test's choice never reaches the next. */
function clearCookies() {
  for (const pair of document.cookie.split("; ")) document.cookie = `${pair.split("=")[0]}=; Max-Age=0; Path=/`;
}

beforeEach(clearCookies);
afterEach(() => { vi.restoreAllMocks(); clearCookies(); });

it.each([
  ["", null],
  ["se_consent=1.allow", "allow"],
  ["a=1; se_consent=1.deny; b=2", "deny"],
  ["se_consent=2.allow", null],
  ["se_consent=allow", null],
  ["not_se_consent=1.allow", null],
])("reads %j as %j", (cookies, choice) => {
  expect(readConsent(cookies)).toBe(choice);
});

it("shares one 180-day cookie across standardenvs.com and its subdomains only", () => {
  const shared = "se_consent=1.allow; Path=/; Max-Age=15552000; SameSite=Lax; Domain=.standardenvs.com; Secure";
  expect(consentCookie("allow", { hostname: "dev.standardenvs.com", protocol: "https:" })).toBe(shared);
  expect(consentCookie("allow", { hostname: "standardenvs.com", protocol: "https:" })).toBe(shared);
  expect(consentCookie("deny", { hostname: "notstandardenvs.com", protocol: "https:" })).toBe("se_consent=1.deny; Path=/; Max-Age=15552000; SameSite=Lax; Secure");
  expect(consentCookie("deny", { hostname: "localhost", protocol: "http:" })).toBe("se_consent=1.deny; Path=/; Max-Age=15552000; SameSite=Lax");
});

it("allows tracking only after Allow, and never in an automated browser", () => {
  expect(trackingAllowed()).toBe(false);
  writeConsent("deny");
  expect(trackingAllowed()).toBe(false);
  writeConsent("allow");
  expect(trackingAllowed()).toBe(true);
  const agent = vi.spyOn(navigator, "userAgent", "get").mockReturnValue("Mozilla/5.0 HeadlessChrome/140.0.0.0");
  expect(trackingAllowed()).toBe(false);
  agent.mockRestore();
  Object.defineProperty(navigator, "webdriver", { configurable: true, value: true });
  expect(trackingAllowed()).toBe(false);
  Reflect.deleteProperty(navigator, "webdriver");
  expect(trackingAllowed()).toBe(true);
});

it("removes Google and PostHog cookies on No thanks and leaves every other cookie", () => {
  for (const name of ["_ga", "_ga_2EKNLD9JW6", "_gid", "_gat_x", "_gcl_au", "ph_phc_key_posthog", "_gamma", "session"]) document.cookie = `${name}=1; Path=/`;
  writeConsent("deny");
  expect(document.cookie.split("; ").sort()).toEqual(["_gamma=1", "se_consent=1.deny", "session=1"]);
});

it("expires a tracker cookie on the host and on each parent domain", () => {
  document.cookie = "_ga=1; Path=/";
  const write = vi.spyOn(document, "cookie", "set");
  clearTrackerCookies("dev.standardenvs.com");
  expect(write.mock.calls.map(([cookie]) => cookie)).toEqual([
    "_ga=; Path=/; Max-Age=0",
    "_ga=; Path=/; Max-Age=0; Domain=dev.standardenvs.com",
    "_ga=; Path=/; Max-Age=0; Domain=standardenvs.com",
  ]);
});

it("tells subscribers about a choice here, and about one made in another tab when this one is focused", () => {
  const listener = vi.fn();
  const stop = onConsentChange(listener);
  writeConsent("allow");
  expect(listener).toHaveBeenCalledTimes(1);
  window.dispatchEvent(new Event("focus"));
  expect(listener).toHaveBeenCalledTimes(2);
  stop();
  writeConsent("deny");
  window.dispatchEvent(new Event("focus"));
  expect(listener).toHaveBeenCalledTimes(2);
});
