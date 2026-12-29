import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { cleanReferrer, fullLoadHref, isPublicGuide, loadTagManager, stopTagManager, tagManagerLoaded } from "./tag-manager";

beforeEach(() => { window.history.replaceState({}, "", "/docs/quickstart?utm_source=test&utm_campaign=launch&secret=PRIVATE#top"); });
afterEach(() => {
  vi.restoreAllMocks();
  document.head.replaceChildren();
  document.body.replaceChildren();
  for (const name of ["dataLayer", "google_tag_data", "ga-disable-G-COOKIE1", "ga-disable-G-LISTED1"]) Reflect.deleteProperty(window, name);
  for (const name of ["_ga", "_ga_COOKIE1"]) document.cookie = `${name}=; Max-Age=0; Path=/`;
  window.history.replaceState({}, "", "/");
});

it.each([
  ["/docs", true], ["/docs/", true], ["/docs/quickstart", true],
  ["/docs/quickstart/edit", false], ["/docsx", false], ["/benchmarks", false], ["/", false],
])("treats %s as a public guide: %s", (path, guide) => {
  expect(isPublicGuide(path)).toBe(guide);
});

it.each([
  ["", ""],
  ["https://dev.standardenvs.com/benchmarks/PRIVATE-ID?q=1", "https://dev.standardenvs.com/"],
  ["https://www.google.com/search?q=private+words", "https://www.google.com/"],
  ["not a url", ""],
])("sends the referrer %j as %j", (referrer, sent) => {
  expect(cleanReferrer(referrer)).toBe(sent);
});

it("loads the container once and sends one page view with a clean address and its ad source", () => {
  document.title = "Quickstart";
  vi.spyOn(document, "referrer", "get").mockReturnValue(`${window.location.origin}/benchmarks/PRIVATE-ID`);
  expect(tagManagerLoaded()).toBe(false);
  loadTagManager("GTM-TEST");
  loadTagManager("GTM-TEST");
  expect([...document.querySelectorAll("script")].map((script) => script.src)).toEqual(["https://www.googletagmanager.com/gtm.js?id=GTM-TEST"]);
  expect(tagManagerLoaded()).toBe(true);
  const layer = (window as unknown as { dataLayer: object[] }).dataLayer;
  // Google reads a command only from an `arguments` object, never from an array.
  expect(Object.prototype.toString.call(layer[0])).toBe("[object Arguments]");
  expect(Array.from(layer[0] as ArrayLike<unknown>)).toEqual(["set", {
    send_page_view: false,
    page_location: `${window.location.origin}/docs/quickstart`,
    page_referrer: `${window.location.origin}/`,
    page_title: "Quickstart",
    campaign_source: "test",
    campaign_name: "launch",
  }]);
  expect(layer[1]).toMatchObject({ event: "gtm.js" });
  expect(Array.from(layer[2] as ArrayLike<unknown>)).toEqual(["event", "page_view", {}]);
  expect(layer).toHaveLength(3);
  expect(JSON.stringify(layer.map((entry) => Array.from(entry as ArrayLike<unknown>)))).not.toContain("PRIVATE");
});

it("switches off each Google Analytics property its cookie or the container names", () => {
  document.cookie = "_ga=1; Path=/";
  document.cookie = "_ga_COOKIE1=1; Path=/";
  Object.assign(window, { google_tag_data: { tidr: { container: { "GTM-TEST": {}, "G-LISTED1": {} } } } });
  stopTagManager();
  expect(Object.keys(window).filter((key) => key.startsWith("ga-disable-")).sort()).toEqual(["ga-disable-G-COOKIE1", "ga-disable-G-LISTED1"]);
});

/** Click a link the way a visitor does and return what the full-load rule makes of it. */
function click(attributes: Record<string, string>, init: MouseEventInit = {}): string | null {
  const link = document.createElement("a");
  for (const [name, value] of Object.entries(attributes)) link.setAttribute(name, value);
  const label = link.appendChild(document.createElement("span"));
  document.body.append(link);
  let href: string | null = null;
  document.addEventListener("click", (event) => { href = fullLoadHref(event); event.preventDefault(); }, { capture: true, once: true });
  label.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ...init }));
  return href;
}

it("makes a same-site link a full page load and leaves every other click alone", () => {
  expect(click({ href: "/benchmarks?docs=runs" })).toBe(`${window.location.origin}/benchmarks?docs=runs`);
  expect(click({ href: "/docs/runs" })).toBe(`${window.location.origin}/docs/runs`);
  expect(click({ href: "#next" })).toBeNull();
  expect(click({ href: "https://harborframework.com/docs" })).toBeNull();
  expect(click({ href: "/benchmarks", target: "_blank" })).toBeNull();
  expect(click({ href: "/file.zip", download: "" })).toBeNull();
  expect(click({ href: "/benchmarks" }, { metaKey: true })).toBeNull();
  expect(click({ href: "/benchmarks" }, { button: 1 })).toBeNull();
});

it("remembers an allowed visitor's source for the public site, which has no consent provider", () => {
  document.cookie = "se_consent=1.allow; Path=/";
  vi.spyOn(performance, "getEntriesByType").mockReturnValue([{ name: window.location.href } as PerformanceEntry]);
  loadTagManager("GTM-TEST");
  expect(document.cookie).toContain("se_source=1.utm_source=test&utm_campaign=launch");
  for (const name of ["se_consent", "se_source"]) document.cookie = `${name}=; Max-Age=0; Path=/`;
});
