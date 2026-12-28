import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const route = vi.hoisted(() => ({ path: "/benchmarks" }));
const google = vi.hoisted(() => ({ load: vi.fn(), stop: vi.fn(), loaded: false }));
vi.mock("next/navigation", () => ({ usePathname: () => route.path }));
vi.mock("@/lib/tag-manager", async (original) => ({
  ...(await original<typeof import("@/lib/tag-manager")>()),
  loadTagManager: (id: string) => { google.loaded = true; google.load(id); },
  stopTagManager: google.stop,
  tagManagerLoaded: () => google.loaded,
}));

import { AnalyticsChoicesButton, AnalyticsConsentProvider } from "./analytics-consent";

/** Open the page at `path` with this container key. */
function open(path: string, gtmId: string | null = "GTM-TEST") {
  route.path = path;
  window.history.replaceState({}, "", path);
  return render(<AnalyticsConsentProvider settings={{ gtmId }}><a href="/elsewhere">App</a><AnalyticsChoicesButton /></AnalyticsConsentProvider>);
}

const bar = () => screen.queryByRole("region", { name: "Analytics choices" });
const assign = vi.fn();
const reload = vi.fn();

beforeEach(() => {
  google.loaded = false;
  const real = window.location;
  // jsdom's own `assign` and `reload` cannot be replaced, so the page gets a location that reads the real one.
  vi.stubGlobal("location", {
    assign, reload,
    get origin() { return real.origin; }, get hostname() { return real.hostname; }, get protocol() { return real.protocol; },
    get pathname() { return real.pathname; }, get search() { return real.search; }, get hash() { return real.hash; },
  });
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  document.cookie = "se_consent=; Max-Age=0; Path=/";
  window.history.replaceState({}, "", "/");
});

it("shows no bar, no link and no container when the deployment has no key", () => {
  const page = open("/docs/quickstart", null);
  expect(bar()).toBeNull();
  expect(screen.queryByRole("button", { name: "Analytics choices" })).toBeNull();
  page.unmount();
  document.cookie = "se_consent=1.allow; Path=/";
  open("/docs/quickstart", null);
  expect(google.load).not.toHaveBeenCalled();
});

it("asks until someone chooses, with two buttons that look the same, and loads nothing before", async () => {
  open("/docs/quickstart");
  expect(bar()).toBeInTheDocument();
  expect(google.load).not.toHaveBeenCalled();
  const no = screen.getByRole("button", { name: "No thanks" });
  const yes = screen.getByRole("button", { name: "Allow analytics" });
  expect(no.className).toBe(yes.className);
  expect(screen.getByRole("link", { name: "Details" })).toHaveAttribute("href", "https://standardenvs.com/privacy/#site-analytics");
  await userEvent.click(yes);
  expect(bar()).toBeNull();
  expect(document.cookie).toContain("se_consent=1.allow");
  expect(google.load).toHaveBeenCalledExactlyOnceWith("GTM-TEST");
});

it("keeps No thanks, and Analytics choices opens the bar again and takes focus back", async () => {
  document.cookie = "se_consent=1.deny; Path=/";
  open("/docs/quickstart");
  expect(bar()).toBeNull();
  const link = screen.getByRole("button", { name: "Analytics choices" });
  await userEvent.click(link);
  expect(bar()).toHaveFocus();
  await userEvent.click(screen.getByRole("button", { name: "No thanks" }));
  expect(bar()).toBeNull();
  expect(link).toHaveFocus();
  expect(google.load).not.toHaveBeenCalled();
});

it.each(["/benchmarks", "/docs/quickstart/edit"])("never loads the container in a document that opened on %s", (path) => {
  document.cookie = "se_consent=1.allow; Path=/";
  const page = open(path);
  route.path = "/docs/quickstart";
  window.history.replaceState({}, "", "/docs/quickstart");
  page.rerender(<AnalyticsConsentProvider settings={{ gtmId: "GTM-TEST" }}>guide</AnalyticsConsentProvider>);
  expect(google.load).not.toHaveBeenCalled();
});

it("leaves a tracked guide by a full page load, and an untracked one by the router", async () => {
  document.cookie = "se_consent=1.allow; Path=/";
  const page = open("/docs/quickstart");
  await userEvent.click(screen.getByRole("link", { name: "App" }));
  expect(assign).toHaveBeenCalledExactlyOnceWith(`${window.location.origin}/elsewhere`);
  page.unmount();
  assign.mockClear();
  document.cookie = "se_consent=1.deny; Path=/";
  google.loaded = false;
  open("/docs/quickstart");
  await userEvent.click(screen.getByRole("link", { name: "App" }));
  expect(assign).not.toHaveBeenCalled();
});

it("stops Google and reloads when the choice turns to No thanks, here or in another tab", async () => {
  document.cookie = "se_consent=1.allow; Path=/";
  open("/docs/quickstart");
  document.cookie = "se_consent=1.deny; Path=/";
  act(() => { window.dispatchEvent(new Event("focus")); });
  expect(google.stop).toHaveBeenCalledOnce();
  expect(reload).toHaveBeenCalledOnce();
  expect(google.stop.mock.invocationCallOrder[0]).toBeLessThan(reload.mock.invocationCallOrder[0]!);
});

it("stops Google and reloads when a tracked guide turns into another page without a page load", () => {
  document.cookie = "se_consent=1.allow; Path=/";
  const page = open("/docs/quickstart");
  expect(google.load).toHaveBeenCalledOnce();
  route.path = "/benchmarks";
  page.rerender(<AnalyticsConsentProvider settings={{ gtmId: "GTM-TEST" }}>app</AnalyticsConsentProvider>);
  expect(google.stop).toHaveBeenCalledOnce();
  expect(reload).toHaveBeenCalledOnce();
});

it("removes a tracker cookie left behind when the stored choice is already No thanks", () => {
  document.cookie = "se_consent=1.deny; Path=/";
  document.cookie = "_ga_LEFT1=1; Path=/";
  open("/benchmarks");
  expect(document.cookie).toBe("se_consent=1.deny");
});

it("switches Google off while its cookie can still name the property, then removes the cookie", async () => {
  document.cookie = "se_consent=1.allow; Path=/";
  open("/docs/quickstart");
  document.cookie = "_ga_TEST1=1; Path=/";
  let seen = "";
  google.stop.mockImplementationOnce(() => { seen = document.cookie; });
  await userEvent.click(screen.getByRole("button", { name: "Analytics choices" }));
  await userEvent.click(screen.getByRole("button", { name: "No thanks" }));
  expect(seen).toContain("_ga_TEST1=1");
  expect(document.cookie).toBe("se_consent=1.deny");
});

it("loads nothing for an automated browser that chose Allow", () => {
  document.cookie = "se_consent=1.allow; Path=/";
  Object.defineProperty(navigator, "webdriver", { configurable: true, value: true });
  open("/docs/quickstart");
  Reflect.deleteProperty(navigator, "webdriver");
  expect(google.load).not.toHaveBeenCalled();
});

it("gives a pane that scrolls under the bar room at its end, and takes it back after a choice", async () => {
  /** Place an element on the screen; jsdom lays nothing out. */
  const place = (element: Element, left: number, top: number, right: number, bottom: number) => {
    vi.spyOn(element, "getBoundingClientRect").mockReturnValue({ left, top, right, bottom } as DOMRect);
  };
  /** Add a scrolling pane that ends at `bottom`. */
  const pane = (right: number, bottom: number) => {
    const element = document.body.appendChild(document.createElement("div"));
    element.style.paddingBottom = "10px";
    Object.defineProperties(element, { scrollHeight: { value: 2000 }, clientHeight: { value: 500 } });
    place(element, 0, 100, right, bottom);
    return element;
  };
  open("/benchmarks");
  place(bar()!, 1044, 689, 1424, 884);
  place(bar()!.querySelector("svg")!, 1280, 617, 1404, 689);
  const [under, above, beside] = [pane(1440, 900), pane(1440, 610), pane(900, 900)];
  for (const element of [under, above, beside, under]) element.dispatchEvent(new Event("scroll"));
  expect([under, above, beside].map((element) => element.style.paddingBottom)).toEqual(["293px", "10px", "10px"]);
  expect(document.documentElement).toHaveAttribute("data-consent-bar");
  await userEvent.click(screen.getByRole("button", { name: "No thanks" }));
  expect(under.style.paddingBottom).toBe("10px");
  expect(document.documentElement).not.toHaveAttribute("data-consent-bar");
  for (const element of [under, above, beside]) element.remove();
});
