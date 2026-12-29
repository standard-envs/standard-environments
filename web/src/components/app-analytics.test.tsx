import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { CaptureResult, PostHogConfig } from "posthog-js";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { writeConsent } from "@/lib/analytics-consent";
import { IdentityProvider } from "@/lib/identity";
import { AccountScopedShell } from "./account-scoped-shell";
import { AnalyticsChoicesButton, AnalyticsConsentProvider } from "./analytics-consent";

const browser = vi.hoisted(/** Observe what would cross the SDK boundary. */ () => ({
  events: [] as CaptureResult[], recording: false, loads: 0, org: "shared-org", changed: false,
  config: undefined as Partial<PostHogConfig> | undefined,
  profile: undefined as { building: string | null; heardAbout: string | null } | undefined,
}));
const shell = vi.hoisted(/** Keep the signed-in tree, without its network transports. */ () => ({
  children: /** Render the provider's contents. */ ({ children }: { children: ReactNode }) => children,
}));
vi.mock("@/components/app-shell", /** No navigation chrome. */ () => ({ AppShell: shell.children }));
vi.mock("@/components/profile-gate", /** Skip reading a profile. */ () => ({ ProfileGate: shell.children }));
vi.mock("@/data/profile-hooks", /** Simulate saved owner profile updates. */ () => ({
  useProfile: /** Return the current account's saved fields. */ (userId: string) => ({
    data: userId === "viewer" ? browser.profile : undefined,
  }),
}));
vi.mock("@/data/access-reset", /** No cached reads. */ () => ({ AccessReset: vi.fn() }));
vi.mock("@/lib/live-events", /** No subscriptions. */ () => ({ LiveEventsProvider: shell.children }));
vi.mock("@/lib/zero-reads", /** No replica. */ () => ({ ZeroReadProvider: shell.children }));
vi.mock("@/lib/benchmark-session", /** Simulate another tab changing accounts. */ () => ({
  BenchmarkSession: shell.children,
  useBenchmarkSessionStatus: /** Read session state. */ () => browser.changed ? "identity-changed" : "ready",
}));
vi.mock("@/app/(app)/tasks/organization-work", /** Simulate a membership change. */ () => ({
  useSharedOrganization: /** Return the current membership. */ () => ({ sharedId: browser.org }),
}));
vi.mock("next/navigation", /** Drive the router from browser history. */ () => ({
  usePathname: /** Return the current route. */ () => location.pathname,
}));
vi.mock("posthog-js/dist/posthog-recorder", /** No browser recorder in jsdom. */ () => ({}));
vi.mock("posthog-js/no-external", /** Simulate SDK enrichment before dispatch. */ () => ({
  /** A browser client with no network. */
  PostHog: class {
    /** Save the actual dispatch policy. */
    init(_key: string, config: Partial<PostHogConfig>) {
      browser.loads++;
      browser.config = config;
      browser.recording = !config.disable_session_recording;
      return this;
    }
    /** Add the URL fields that a manual capture alone cannot suppress. */
    capture(event: string, properties: Record<string, unknown> = {}, $set?: Record<string, unknown>) {
      const data = {
        uuid: "event", event, $set, $set_once: { $initial_current_url: location.href },
        properties: { token: "example", distinct_id: browser.config?.bootstrap?.distinctID, $session_id: "session", $window_id: "window",
          $current_url: location.href, $pathname: location.pathname, $referrer: "/trials/private-ref", ...properties },
      };
      const filter = browser.config?.before_send;
      const sent = typeof filter === "function" ? filter(data) : data;
      if (sent) browser.events.push(sent);
    }
    /** PostHog updates the person when the verified id matches the bootstrap. */
    identify(id: string, properties: Record<string, unknown>) {
      if (id === browser.config?.bootstrap?.distinctID) this.setPersonProperties(properties);
      else this.capture("$identify", { distinct_id: id }, properties);
    }
    /** Update the same person's fields. */
    setPersonProperties(properties: Record<string, unknown>) { this.capture("$set", { $set: properties }); }
    /** Start recording. */
    startSessionRecording() { browser.recording = true; }
    /** Stop recording. */
    stopSessionRecording() { browser.recording = false; }
    /** Dispose of the recorder. */
    async shutdown() { browser.recording = false; }
  },
}));

/** Render a document with an unrelated private destination and user-entered text. */
function page(path: string, posthogKey: string | null = "example", verified = true) {
  history.replaceState({}, "", path);
  return <AnalyticsConsentProvider settings={{ gtmId: null, posthogKey }}>
    <IdentityProvider initialIdentity={{ userId: "viewer", email: "member@example.test", displayName: "private-name", role: "lab", canReview: false }}>
      <AccountScopedShell profileGate={verified}>
        <AnalyticsChoicesButton />
        <button title="private-title" data-id="private-id">private-text</button>
      </AccountScopedShell>
    </IdentityProvider>
  </AnalyticsConsentProvider>;
}

/** Let pending imports and the resulting effects finish. */
async function settle() {
  await act(/** Resolve dynamic SDK modules. */ async () => { await vi.dynamicImportSettled(); });
}

afterEach(/** Isolate each account and choice. */ () => {
  cleanup();
  vi.restoreAllMocks();
  Reflect.deleteProperty(navigator, "webdriver");
  document.cookie = "se_consent=; Max-Age=0; Path=/";
  history.replaceState({}, "", "/");
  browser.events.length = browser.loads = 0;
  browser.recording = browser.changed = false;
  browser.org = "shared-org";
  browser.config = undefined;
  browser.profile = undefined;
});

it("waits for Allow, sends a clean view and click, and stops on No thanks", async () => {
  render(page("/benchmarks?search=private-query#private-hash"));
  await settle();
  expect(browser.loads).toBe(0);
  fireEvent.click(screen.getByText("Allow analytics"));
  await settle();
  expect(browser.recording).toBe(true);
  fireEvent.click(screen.getByText("private-text"));
  expect(browser.events).toMatchObject([
    { event: "$set", properties: { distinct_id: "viewer" }, $set: { email: "member@example.test", organization_id: "shared-org" } },
    { event: "$pageview", properties: { $current_url: location.origin + "/benchmarks", $pathname: "/benchmarks" } },
    { event: "click", properties: { control: "button" } },
  ]);
  expect(JSON.stringify(browser.events)).not.toContain("private-");
  document.cookie = "ph_example_posthog=old; Path=/";
  fireEvent.click(screen.getByText("Analytics choices"));
  fireEvent.click(screen.getByText("No thanks"));
  expect(document.cookie).not.toContain("ph_example");
  expect(browser.recording).toBe(false);
  fireEvent.click(screen.getByText("private-text"));
  expect(browser.events).toHaveLength(3);
});

it("drops excluded routes even during navigation and resumes only on an eligible page", async () => {
  writeConsent("allow");
  const tree = render(page("/tasks"));
  for (const path of ["/tasks?section=workflows", "/tasks/traces/private-id", "/benchmarks/custom/private-id",
    "/benchmarks/analyses/private-id", "/trials/private-id", "/bench/private-id", "/harnesses/versions/private-id",
    "/settings", "/settings?section=usage", "/settings?section=api-keys", "/auth/sign-in", "/docs/setup", "/unknown"]) {
    tree.rerender(page(path));
    await settle();
    expect(browser.loads, path).toBe(0);
  }
  tree.rerender(page("/campaigns/private-id?group=private-run"));
  await settle();
  expect(browser.recording).toBe(true);
  expect(browser.events.at(-1)?.properties.$pathname).toBe("/campaigns/:id");
  expect(JSON.stringify(browser.events)).not.toContain("private-");
  history.pushState({}, "", "/settings");
  fireEvent.click(screen.getByText("private-text"));
  tree.rerender(page("/settings"));
  expect(browser.recording).toBe(false);
  expect(browser.events).toHaveLength(2);
  tree.rerender(page("/mcp"));
  await settle();
  expect(browser.recording).toBe(true);
  expect(browser.events.at(-1)?.properties.$pathname).toBe("/mcp");
  tree.rerender(page("/mcp/private-slug"));
  await settle();
  expect(browser.events.at(-1)?.properties.$pathname).toBe("/mcp/:id");
  expect(browser.loads).toBe(2);
});

it("keeps automation, unconfigured deployments and development fixtures out even after Allow", async () => {
  writeConsent("allow");
  const tree = render(page("/mcp", null));
  await settle();
  tree.rerender(page("/mcp", "example", false));
  await settle();
  const agent = vi.spyOn(navigator, "userAgent", "get").mockReturnValue("HeadlessChrome/140");
  tree.rerender(page("/harnesses"));
  await settle();
  agent.mockRestore();
  Object.defineProperty(navigator, "webdriver", { configurable: true, value: true });
  tree.rerender(page("/benchmarks"));
  await settle();
  expect(browser.loads).toBe(0);
  Reflect.deleteProperty(navigator, "webdriver");
  tree.rerender(page("/harnesses"));
  await settle();
  expect(browser.recording).toBe(true);
});

it("rejects stale startup, updates membership without a new view and tears down on account change", { timeout: 1000 }, async () => {
  writeConsent("allow");
  const tree = render(page("/mcp"));
  tree.rerender(page("/tasks"));
  await settle();
  expect(browser.loads).toBe(0);
  tree.rerender(page("/benchmarks/custom"));
  await settle();
  browser.org = "new-org";
  tree.rerender(page("/benchmarks/custom"));
  await settle();
  expect(browser.events.at(-1)?.$set?.organization_id).toBe("new-org");
  expect(browser.events.filter(/** Count views only. */ (event) => event.event === "$pageview")).toHaveLength(1);
  browser.changed = true;
  tree.rerender(page("/benchmarks/custom"));
  expect(browser.recording).toBe(false);
});

it("masks inputs, attributes and replay addresses and honors denial before focus returns", { timeout: 1000 }, async () => {
  writeConsent("allow");
  render(page("/benchmarks/private-id?group=private-run"));
  await settle();
  expect(browser.config?.bootstrap).toMatchObject({ distinctID: "viewer", isIdentifiedID: true });
  const replay = browser.config?.session_recording;
  expect(replay).toMatchObject({ maskAllInputs: true, maskAllElementAttributes: true, recordHeaders: false, recordBody: false });
  const navigation = { name: location.href, startTime: 0, duration: 5, entryType: "navigation", isInitial: true };
  expect(replay?.maskCapturedNetworkRequestFn?.(navigation)?.name).toBe(location.origin + "/benchmarks/:id");
  document.cookie = "se_consent=1.deny; Path=/";
  fireEvent.click(screen.getByText("private-text"));
  expect(browser.events).toHaveLength(2);
  act(/** Notice the other site's choice. */ () => { window.dispatchEvent(new Event("focus")); });
  expect(browser.recording).toBe(false);
});

it("sends saved answers only on the allowed person update", /** A profile can arrive after the initial view. */ async () => {
  writeConsent("allow");
  const tree = render(page("/mcp"));
  await settle();
  const base = { email: "member@example.test", organization_id: "shared-org" };
  expect(browser.events[0]?.$set).toEqual(base);
  browser.profile = { building: null, heardAbout: null };
  tree.rerender(page("/mcp"));
  await settle();
  expect(browser.events.map(/** A skip adds no properties. */ (event) => event.event)).toEqual(["$set", "$pageview"]);
  browser.profile = { building: "Robotics", heardAbout: "A friend" };
  tree.rerender(page("/mcp"));
  await settle();
  expect(browser.events.at(-1)?.$set).toEqual({ ...base, building: "Robotics", heard_about: "A friend" });
  expect(browser.events.filter(/** Count views. */ (event) => event.event === "$pageview")).toHaveLength(1);
  fireEvent.click(screen.getByText("private-text"));
  expect(JSON.stringify(browser.events.filter(/** Exclude the person updates. */ (event) => event.event !== "$set")))
    .not.toMatch(/Robotics|A friend/);
});

it("keeps a skipped question out of the initial person properties after Allow", /** Consent may follow a partial save. */ async () => {
  browser.profile = { building: null, heardAbout: "A friend" };
  render(page("/benchmarks"));
  await settle();
  expect(browser.events).toEqual([]);
  fireEvent.click(screen.getByText("Allow analytics"));
  await settle();
  expect(browser.events[0]?.$set).toEqual({
    email: "member@example.test", organization_id: "shared-org", heard_about: "A friend",
  });
});
