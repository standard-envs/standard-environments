import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { compile } from "tailwindcss";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Identity } from "@/contracts";
import { IdentityProvider } from "@/lib/identity";
import * as identityStore from "@/lib/identity-store";
import { useMarkContent } from "@/lib/page-reads";
import { loads } from "@/test/beacons";

import { AppShell } from "./app-shell";

const navigation = vi.hoisted(() => ({ pathname: "/tasks" }));
const pageViews = vi.hoisted(() => ({ sendPageView: vi.fn() }));
const queryClient = vi.hoisted(() => ({ cancelQueries: vi.fn(async () => {}), removeQueries: vi.fn() }));
const auth = vi.hoisted(() => {
  const state: { resolve?: () => void; signOutAccount: ReturnType<typeof vi.fn> } = { signOutAccount: vi.fn(() => new Promise<void>((resolve) => { state.resolve = resolve; })) };
  return state;
});

vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({
  useSearchParams: /** Return the mocked search params. */ () => new URLSearchParams(window.location.search),
  usePathname: () => navigation.pathname,
  useRouter: () => ({ push: vi.fn() }),
}));
vi.mock("@/data/page-views-client", () => pageViews);
vi.mock("@/app/auth/actions", () => ({ signOutAccount: auth.signOutAccount }));
vi.mock("next/dynamic", /** Keep the shell test independent of reader data. */ () => ({ default: /** Supply a lightweight reader. */ () => /** Render the reader stub. */ function Reader() { return <p>Guide content</p>; } }));
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-query")>()),
  useQueryClient: () => queryClient,
}));

const NO_NAME: Identity = { userId: "ge-alice", displayName: "", role: "contributor", canReview: false };

/** The shell in fixture sign-in, or under a WorkOS-verified identity. */
function renderShell(verified?: Identity) {
  const shell = <AppShell><p>workspace</p></AppShell>;
  render(verified ? <IdentityProvider initialIdentity={verified}>{shell}</IdentityProvider> : shell);
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  navigation.pathname = "/tasks";
  pageViews.sendPageView.mockClear();
  queryClient.cancelQueries.mockClear();
  queryClient.removeQueries.mockClear();
  auth.signOutAccount.mockClear();
});

afterEach(() => { vi.unstubAllGlobals(); });

describe("AppShell page views", () => {
  it("sends one page view per pathname, on first load and on each navigation", () => {
    const shell = <AppShell><p>workspace</p></AppShell>;
    const { rerender } = render(shell);
    expect(pageViews.sendPageView.mock.calls).toEqual([["/tasks"]]);

    rerender(<AppShell><p>workspace again</p></AppShell>);
    expect(pageViews.sendPageView).toHaveBeenCalledTimes(1);

    navigation.pathname = "/runs/0b8e";
    rerender(<AppShell><p>workspace</p></AppShell>);
    expect(pageViews.sendPageView.mock.calls).toEqual([["/tasks"], ["/runs/0b8e"]]);
  });
});

describe("AppShell page clock", () => {
  /** A page that has its content on screen the moment it mounts, as a cached one does. */
  function Cached() {
    useMarkContent(true);
    return <p>cached</p>;
  }

  it("starts a page view's clock before the page's own effects, so content already cached is timed on the new page", () => {
    window.history.pushState({}, "", "/clock/first?view=runs");
    navigation.pathname = "/clock/first";
    const { rerender } = render(<AppShell><Cached key="first" /></AppShell>);
    expect(loads()).toMatchObject([{ path: "/clock/first", view: "runs" }]);

    // A route change is a page view; so is a view change on the same path; a sort or offset is neither.
    window.history.pushState({}, "", "/clock/second");
    navigation.pathname = "/clock/second";
    rerender(<AppShell><Cached key="second" /></AppShell>);
    window.history.pushState({}, "", "/clock/second?view=leaderboard");
    rerender(<AppShell><Cached key="third" /></AppShell>);
    window.history.pushState({}, "", "/clock/second?view=leaderboard&sort=reward");
    rerender(<AppShell><Cached key="fourth" /></AppShell>);
    expect(loads().map((body) => [body.path, body.view, body.nav])).toEqual([["/clock/first", "runs", expect.any(String)], ["/clock/second", null, "soft"], ["/clock/second", "leaderboard", "soft"]]);
  });
});

it("does not record extra page views when the documentation dock opens and closes", /** Does not record extra page views when the documentation dock opens and closes. */ async () => {
  localStorage.clear();
  const user = userEvent.setup();
  renderShell();
  await user.click(screen.getByRole("button", { name: "Open documentation" }));
  await user.click(screen.getByText("Close", { selector: "button" }));
  expect(pageViews.sendPageView.mock.calls).toEqual([["/tasks"]]);
});

describe("AppShell own name", () => {
  it("shows no name and no name prompt in the header, even for a named verified identity", () => {
    renderShell({ ...NO_NAME, displayName: "Ada Lovelace" });

    expect(screen.queryByText("Add your name")).not.toBeInTheDocument();
    expect(screen.queryByText("Ada Lovelace")).not.toBeInTheDocument();
    expect(document.body).not.toHaveTextContent("ge-alice");
  });
});

describe("AppShell narrow-screen controls", () => {
  it("links the app brand to benchmarks while keeping Tasks available", () => {
    render(<AppShell><p>workspace</p></AppShell>);
    expect(screen.getByRole("link", { name: "standard environments" })).toHaveAttribute("href", "/benchmarks");
    expect(screen.getByRole("link", { name: "Hub" })).toHaveAttribute("href", "/tasks");
  });

  it("keeps palette, theme, and identity controls on a click path", async () => {
    const user = userEvent.setup();
    render(
      <AppShell>
        <p>workspace</p>
      </AppShell>,
    );

    const palette = screen.getByRole("button", { name: "Open command palette" });
    const theme = screen.getByRole("button", { name: "Toggle theme" });
    const role = screen.getByRole("button", {
      name: "Switch identity role; current role contributor",
    });

    expect(palette).not.toHaveClass("hidden");
    expect(theme.parentElement).not.toHaveClass("hidden");
    expect(role).toHaveClass("lg:hidden");

    await user.click(role);
    expect(
      screen.getByRole("button", {
        name: "Switch identity role; current role lab",
      }),
    ).toBeInTheDocument();
  });

  it("opens a labelled modal palette and returns focus on escape", async () => {
    const user = userEvent.setup();
    render(<AppShell><p>workspace</p></AppShell>);
    const trigger = screen.getByRole("button", { name: "Open command palette" });

    await user.click(trigger);

    expect(
      screen.getByRole("dialog", { name: "Command palette" }),
    ).toHaveAttribute("aria-modal", "true");
    expect(screen.getByRole("combobox", { name: "Search commands" })).toHaveFocus();
    await user.tab({ shift: true });
    expect(screen.getAllByRole("option").at(-1)).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("combobox", { name: "Search commands" })).toHaveFocus();

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  it("hides the dev identity switcher for a verified (production/OIDC) identity (ticket 403)", () => {
    const verified: Identity = {
      userId: "ge-alice", displayName: "Alice", role: "contributor", canReview: false,
    };
    render(
      <IdentityProvider initialIdentity={verified}>
        <AppShell><p>workspace</p></AppShell>
      </IdentityProvider>,
    );

    expect(screen.queryByText("contributor")).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/Switch identity role/)).not.toBeInTheDocument();
    expect(screen.queryByText("Alice")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sign out" })).toBeInTheDocument();
  });
});

it("clears private editor recovery when an operator loses access", /** Clears private editor recovery when an operator loses access. */ async () => {
  const recovery = await import("@/components/docs/docs-editor-recovery");
  identityStore.setIdentity(identityStore.PRESETS.admin);
  const user = userEvent.setup();
  renderShell();
  recovery.rememberDocsRecovery("dev-admin", "page", { slug: "guide", title: "Private", parent_id: null, position: 0, blocks: [], targets: [] }, "revision");
  expect(recovery.readDocsRecovery("dev-admin", "page")).toBeDefined();
  await user.click(screen.getByRole("button", { name: "contributor" }));
  expect(recovery.readDocsRecovery("dev-admin", "page")).toBeUndefined();
});

it("makes the header inert for the narrow docs modal and restores focus on close", /** Makes the header inert for the narrow docs modal and restores focus on close. */ async () => {
  vi.stubGlobal("matchMedia", vi.fn(/** Supply the narrow-screen media query. */ () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() })));
  localStorage.clear();
  const user = userEvent.setup();
  renderShell();
  const trigger = screen.getByRole("button", { name: "Open documentation" });
  await user.click(trigger);
  expect(trigger.closest("header")).toHaveAttribute("inert");
  expect(screen.getByRole("dialog", { name: "Documentation" })).toHaveAttribute("aria-modal", "true");
  await user.click(within(screen.getByRole("dialog", { name: "Documentation" })).getByRole("button", { name: "Close documentation" }));
  expect(trigger.closest("header")).not.toHaveAttribute("inert");
  expect(trigger).toHaveFocus();
  vi.unstubAllGlobals();
});

it("disables the palette shortcut while the narrow docs modal is open", /** Check only the documentation modal can receive commands. */ async () => {
  vi.stubGlobal("matchMedia", vi.fn(/** Supply the narrow breakpoint. */ () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() })));
  localStorage.clear(); const user = userEvent.setup(); renderShell();
  await user.click(screen.getByRole("button", { name: "Open documentation" }));
  await user.keyboard("{Meta>}k{/Meta}");
  expect(screen.queryByRole("dialog", { name: "Command palette" })).not.toBeInTheDocument();
  await user.click(within(screen.getByRole("dialog", { name: "Documentation" })).getByRole("button", { name: "Close documentation" }));
  await user.keyboard("{Meta>}k{/Meta}");
  const palette = screen.getByRole("dialog", { name: "Command palette" });
  expect(palette).toBeVisible();
  expect(within(palette).getByText("Go to Hub")).toBeVisible();
  vi.unstubAllGlobals();
});

it("names the desktop documentation toggle for its current action", /** Check the toggle describes closing an open dock. */ async () => {
  vi.stubGlobal("matchMedia", vi.fn(/** Provide the desktop breakpoint. */ () => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() })));
  localStorage.clear();
  renderShell();
  fireEvent.click(screen.getByRole("button", { name: "Open documentation" }));
  expect(screen.getByRole("button", { name: "Close documentation", expanded: true })).toBeVisible();
  vi.unstubAllGlobals();
});

it("keeps top nav full header height with vertical scroll suppressed so the active underline stays inside", /** Check compiled nav styles hold height: 100%, overflow-x: auto and overflow-y: hidden beside the -bottom-[11px] underline. */ async () => {
  render(<AppShell><p>workspace</p></AppShell>);
  const nav = screen.getByRole("navigation");
  const active = within(nav).getByRole("link", { name: "Hub" });
  const indicator = active.querySelector("span.h-px");
  expect(indicator).not.toBeNull();
  const compiler = await compile("@tailwind utilities;");
  const sheet = document.createElement("style");
  sheet.textContent = compiler.build([...Array.from(nav.classList), ...Array.from(indicator!.classList)]);
  document.head.appendChild(sheet);
  try {
    const navStyle = window.getComputedStyle(nav);
    const indicatorStyle = window.getComputedStyle(indicator!);
    expect(navStyle.height).toBe("100%");
    expect(navStyle.overflowX).toBe("auto");
    expect(navStyle.overflowY).toBe("hidden");
    expect(indicatorStyle.bottom).toBe("-11px");
  } finally {
    sheet.remove();
  }
});

it("clears and announces the benchmark session before signing out", async () => {
  const messages: unknown[] = [];
  vi.stubGlobal("BroadcastChannel", class {
    onmessage?: (event: { data: unknown }) => void;
    /** Accept the sign-out announcement. */
    constructor() {}
    /** Record the announcement. */
    postMessage(value: unknown) { messages.push(value); }
    /** Leave the shared channel set. */
    close() {}
  });
  const user = userEvent.setup();
  renderShell({ userId: "ge-alice", displayName: "Alice", role: "admin", canReview: true });
  await user.click(screen.getByRole("button", { name: "Sign out" }));
  await waitFor(() => expect(queryClient.removeQueries).toHaveBeenCalled());
  expect(messages).toContainEqual({ scope: "", identity: true, purge: true });
  expect(auth.signOutAccount).toHaveBeenCalledOnce();
  auth.resolve?.();
});
