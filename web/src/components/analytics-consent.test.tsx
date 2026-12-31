import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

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

/** Open the page at `path` with this container key; `guide` marks it as a public guide's own page does. */
function open(path: string, gtmId: string | null = "GTM-TEST", guide = path === "/docs/quickstart") {
  route.path = path;
  window.history.replaceState({}, "", path);
  return render(<AnalyticsConsentProvider settings={{ gtmId, posthogKey: null }}><main data-public-guide={guide ? "" : undefined}><a href="/elsewhere">App</a><AnalyticsChoicesButton /></main></AnalyticsConsentProvider>);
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
  expect(screen.getByRole("heading", { name: "Optional analytics" })).toBeVisible();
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
  page.rerender(<AnalyticsConsentProvider settings={{ gtmId: "GTM-TEST", posthogKey: null }}><main data-public-guide="">guide</main></AnalyticsConsentProvider>);
  expect(google.load).not.toHaveBeenCalled();
});

it("never loads the container at a guide's address when the page there is not a guide", () => {
  document.cookie = "se_consent=1.allow; Path=/";
  open("/docs/quickstart", "GTM-TEST", false);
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
  page.rerender(<AnalyticsConsentProvider settings={{ gtmId: "GTM-TEST", posthogKey: null }}>app</AnalyticsConsentProvider>);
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

it("keeps the No thanks click from a tag that listens on the page", async () => {
  document.cookie = "se_consent=1.allow; Path=/";
  open("/docs/quickstart");
  await userEvent.click(screen.getByRole("button", { name: "Analytics choices" }));
  const tag = vi.fn();
  document.addEventListener("click", tag);
  await userEvent.click(screen.getByRole("button", { name: "No thanks" }));
  document.removeEventListener("click", tag);
  expect(document.cookie).toContain("se_consent=1.deny");
  expect(tag).not.toHaveBeenCalled();
});

describe("room under the bar", () => {
  /** Place an element on the screen; jsdom lays nothing out. */
  const place = (element: Element, left: number, top: number, right: number, bottom: number) => {
    vi.spyOn(element, "getBoundingClientRect").mockReturnValue({ left, top, right, bottom } as DOMRect);
  };
  /** Add a 500px pane that ends at `bottom`, holding `content` pixels; `grows` makes it as tall as they are. */
  const pane = (right: number, bottom: number, { content = 2000, grows = false, parent = document.body as HTMLElement } = {}) => {
    const element = parent.appendChild(document.createElement("div"));
    element.style.cssText = "overflow-y: auto; padding-bottom: 10px";
    const height = () => content + parseFloat(element.style.paddingBottom) - 10;
    Object.defineProperties(element, {
      scrollHeight: { get: () => Math.max(height(), 500) },
      clientHeight: { get: () => grows ? Math.max(height(), 500) : 500 },
    });
    place(element, 0, bottom - 500, right, bottom);
    return element;
  };
  /** Put the bar where a 1440x900 window shows it. */
  const placeBar = () => {
    place(bar()!, 1044, 689, 1424, 884);
    place(bar()!.querySelector("svg")!, 1280, 617, 1404, 689);
  };
  const rooms = (...panes: HTMLElement[]) => panes.map((element) => element.style.paddingBottom);

  beforeEach(() => { vi.stubGlobal("innerHeight", 900); });
  afterEach(() => { document.body.replaceChildren(); });

  it("reaches a pane that never scrolls, and is taken back after a choice", async () => {
    const [under, above, beside, below] = [pane(1440, 900), pane(1440, 610), pane(900, 900), pane(1440, 5321)];
    const inner = pane(1440, 880, { parent: under });
    open("/benchmarks");
    placeBar();
    await waitFor(() => expect(rooms(under)).toEqual(["293px"]));
    expect(rooms(above, beside, below, inner)).toEqual(["10px", "10px", "10px", "10px"]);
    expect(document.documentElement).toHaveAttribute("data-consent-bar");
    await userEvent.click(screen.getByRole("button", { name: "No thanks" }));
    expect(rooms(under)).toEqual(["10px"]);
    expect(document.documentElement).not.toHaveAttribute("data-consent-bar");
  });

  it("follows the window as it changes size, both ways", async () => {
    const under = pane(1440, 900);
    open("/benchmarks");
    placeBar();
    await waitFor(() => expect(rooms(under)).toEqual(["293px"]));
    place(under, 0, 100, 1440, 700);
    window.dispatchEvent(new Event("resize"));
    await waitFor(() => expect(rooms(under)).toEqual(["93px"]));
    place(under, 0, 100, 1440, 600);
    window.dispatchEvent(new Event("resize"));
    await waitFor(() => expect(rooms(under)).toEqual(["10px"]));
  });

  it("reaches a pane that opens later, and one a scroll moves under the bar", async () => {
    const moving = pane(1440, 610);
    open("/benchmarks");
    placeBar();
    await waitFor(() => expect(document.documentElement.style.getPropertyValue("--consent-bar-height")).not.toBe(""));
    const later = pane(1440, 900);
    await waitFor(() => expect(rooms(moving, later)).toEqual(["10px", "293px"]));
    place(moving, 0, 200, 1440, 700);
    moving.dispatchEvent(new Event("scroll"));
    await waitFor(() => expect(rooms(moving)).toEqual(["93px"]));
  });

  it("reads no other element's style while a known pane scrolls, and finds one that starts to scroll", async () => {
    const [under, turned] = [pane(1440, 900), pane(1440, 900)];
    turned.style.overflowY = "visible";
    const bystander = document.body.appendChild(document.createElement("p"));
    open("/benchmarks");
    placeBar();
    await waitFor(() => expect(rooms(under, turned)).toEqual(["293px", "10px"]));
    const styles = vi.spyOn(window, "getComputedStyle");
    place(under, 0, 200, 1440, 700);
    under.dispatchEvent(new Event("scroll"));
    await waitFor(() => expect(rooms(under)).toEqual(["93px"]));
    expect(styles).not.toHaveBeenCalledWith(bystander);
    turned.style.overflowY = "auto";
    turned.dispatchEvent(new Event("scroll"));
    await waitFor(() => expect(rooms(turned)).toEqual(["293px"]));
    styles.mockRestore();
  });

  it("lets a short pane scroll when its end is covered, and leaves one the room would only stretch or not help", async () => {
    const [covered, clear, stretchy] = [pane(1440, 900, { content: 480 }), pane(1440, 900, { content: 100 }), pane(1440, 900, { content: 480, grows: true })];
    open("/benchmarks");
    placeBar();
    await waitFor(() => expect(rooms(covered)).toEqual(["293px"]));
    expect(rooms(clear, stretchy)).toEqual(["10px", "10px"]);
  });
});

it("remembers the visitor's source once they allow it, on a page that never loads Google", async () => {
  vi.spyOn(performance, "getEntriesByType").mockReturnValue([{ name: `${window.location.origin}/auth/sign-in?utm_source=test` } as PerformanceEntry]);
  open("/benchmarks");
  expect(document.cookie).not.toContain("se_source");
  await userEvent.click(screen.getByRole("button", { name: "Allow analytics" }));
  expect(document.cookie).toContain("se_source=1.utm_source=test");
  expect(google.load).not.toHaveBeenCalled();
});
