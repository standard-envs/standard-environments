import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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
  const state: { resolve?: () => void; signOutAccount: ReturnType<typeof vi.fn> } = {
    signOutAccount: vi.fn(() => new Promise<void>((resolve) => { state.resolve = resolve; })),
  };
  return state;
});

vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({
  useSearchParams: /** Return the mocked search params. */ () => new URLSearchParams(window.location.search),
  usePathname: () => navigation.pathname,
  useRouter: () => ({ push: vi.fn() }),
}));
vi.mock("@/data/page-views-client", () => pageViews);
vi.mock("@/app/auth/actions", () => ({ signOutAccount: auth.signOutAccount }));
vi.mock("next/dynamic", /** Keep the shell test independent of reader data. */ () => ({
  default: /** Supply a lightweight reader. */ () => /** Render the reader stub. */ function Reader() { return <p>Guide content</p>; },
}));
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-query")>()),
  useQueryClient: () => queryClient,
}));

const VERIFIED_USER: Identity = {
  userId: "ge-alice",
  displayName: "Ada Lovelace",
  email: "ada@example.com",
  role: "contributor",
  canReview: false,
};

/** Render the shell in fixture sign-in or under a WorkOS-verified identity. */
function renderShell(verified?: Identity) {
  const shell = <AppShell><p>workspace</p></AppShell>;
  render(verified ? <IdentityProvider initialIdentity={verified}>{shell}</IdentityProvider> : shell);
}

/** Open the bottom-left user profile popover and return its trigger button. */
async function openAccountMenu(user: ReturnType<typeof userEvent.setup>) {
  const trigger = document.querySelector<HTMLButtonElement>("[data-user-menu-trigger]");
  expect(trigger).not.toBeNull();
  await user.click(trigger!);
  return trigger!;
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  navigation.pathname = "/tasks";
  window.history.replaceState({}, "", "/tasks");
  pageViews.sendPageView.mockClear();
  queryClient.cancelQueries.mockClear();
  queryClient.removeQueries.mockClear();
  auth.signOutAccount.mockClear();
});

afterEach(() => {
  vi.unstubAllGlobals();
  delete document.documentElement.dataset.theme;
  localStorage.clear();
});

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
    expect(loads().map((body) => [body.path, body.view, body.nav])).toEqual([
      ["/clock/first", "runs", expect.any(String)],
      ["/clock/second", null, "soft"],
      ["/clock/second", "leaderboard", "soft"],
    ]);
  });
});

it("does not record extra page views when the documentation dock opens and closes", async () => {
  localStorage.clear();
  const user = userEvent.setup();
  renderShell();
  await openAccountMenu(user);
  await user.click(screen.getByRole("button", { name: "Open documentation" }));
  await user.click(screen.getByText("Close", { selector: "button" }));
  expect(pageViews.sendPageView.mock.calls).toEqual([["/tasks"]]);
});

describe("AppShell sidebar and user profile menu", () => {
  it("shows display name and email in the bottom-left trigger without exposing userId", () => {
    renderShell(VERIFIED_USER);

    const trigger = document.querySelector<HTMLButtonElement>("[data-user-menu-trigger]");
    expect(trigger).not.toBeNull();
    expect(trigger).toHaveTextContent("Ada Lovelace");
    expect(trigger).toHaveTextContent("ada@example.com");
    expect(document.body).not.toHaveTextContent("ge-alice");
    expect(screen.queryByText("Add your name")).not.toBeInTheDocument();
  });

  it("links the app brand to /tasks and omits the retired Hub nav label", () => {
    renderShell();
    const sidebar = screen.getByRole("complementary", { name: "Sidebar" });
    expect(within(sidebar).getByRole("link", { name: "standard environments" })).toHaveAttribute("href", "/tasks");
    expect(within(sidebar).getByRole("link", { name: "My benchmarks" })).toHaveAttribute("href", "/tasks");
    expect(within(sidebar).queryByRole("link", { name: "Hub" })).not.toBeInTheDocument();
  });

  it("exposes theme, docs, command palette, and local dev role switcher inside the user menu popover", async () => {
    const user = userEvent.setup();
    renderShell();
    await openAccountMenu(user);

    const dialog = screen.getByRole("dialog", { name: "Account menu" });
    expect(within(dialog).getByRole("link", { name: "Settings" })).toHaveAttribute("href", "/settings");
    expect(within(dialog).getByRole("button", { name: "Open documentation" })).toBeVisible();
    expect(within(dialog).getByRole("button", { name: "Open command palette" })).toBeVisible();
    expect(within(dialog).queryByText(/Feedback/i)).not.toBeInTheDocument();
    expect(within(dialog).queryByText(/All systems normal/i)).not.toBeInTheDocument();

    await user.click(within(dialog).getByRole("button", { name: "Light theme" }));
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(localStorage.getItem("ge.theme")).toBe("light");

    await user.click(within(dialog).getByRole("button", { name: "Dark theme" }));
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(localStorage.getItem("ge.theme")).toBe("dark");

    await user.click(within(dialog).getByRole("button", { name: "lab" }));
    expect(within(dialog).getByRole("button", { name: "lab" })).toHaveAttribute("aria-pressed", "true");
  });

  it("opens a labelled modal palette from Quick jump and returns focus on escape", async () => {
    const user = userEvent.setup();
    renderShell();
    const trigger = screen.getByRole("button", { name: "Quick jump" });

    await user.click(trigger);

    expect(screen.getByRole("dialog", { name: "Command palette" })).toHaveAttribute("aria-modal", "true");
    expect(screen.getByRole("combobox", { name: "Search commands" })).toHaveFocus();
    await user.tab({ shift: true });
    expect(screen.getAllByRole("option").at(-1)).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("combobox", { name: "Search commands" })).toHaveFocus();

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  it("returns focus to the persistent account trigger when Command palette opened from the account menu closes", async () => {
    const user = userEvent.setup();
    renderShell();
    const userTrigger = await openAccountMenu(user);
    await user.click(screen.getByRole("button", { name: "Open command palette" }));
    expect(screen.getByRole("dialog", { name: "Command palette" })).toBeVisible();

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "Command palette" })).not.toBeInTheDocument();
    expect(userTrigger).toHaveFocus();
  });

  it("hides the dev identity switcher and shows Sign out for a verified OIDC identity", async () => {
    const user = userEvent.setup();
    renderShell(VERIFIED_USER);
    await openAccountMenu(user);

    const dialog = screen.getByRole("dialog", { name: "Account menu" });
    expect(within(dialog).queryByRole("group", { name: "Switch identity role" })).not.toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Sign out" })).toBeVisible();
  });
});

it("clears private editor recovery when an operator loses access", async () => {
  const recovery = await import("@/components/docs/docs-editor-recovery");
  identityStore.setIdentity(identityStore.PRESETS.admin);
  const user = userEvent.setup();
  renderShell();
  recovery.rememberDocsRecovery("dev-admin", "page", { slug: "guide", title: "Private", parent_id: null, position: 0, blocks: [], targets: [] }, "revision");
  expect(recovery.readDocsRecovery("dev-admin", "page")).toBeDefined();
  await openAccountMenu(user);
  await user.click(screen.getByRole("button", { name: "contributor" }));
  expect(recovery.readDocsRecovery("dev-admin", "page")).toBeUndefined();
});

it("makes the sidebar and mobile header inert for the narrow docs modal and restores focus to the user trigger", async () => {
  vi.stubGlobal("matchMedia", vi.fn(/** Supply the narrow-screen media query. */ () => ({
    matches: true,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  })));
  localStorage.clear();
  const user = userEvent.setup();
  renderShell();
  const userTrigger = await openAccountMenu(user);
  await user.click(screen.getByRole("button", { name: "Open documentation" }));
  expect(screen.getByRole("complementary", { name: "Sidebar" })).toHaveAttribute("inert");
  expect(screen.getByRole("banner")).toHaveAttribute("inert");
  expect(screen.getByRole("dialog", { name: "Documentation" })).toHaveAttribute("aria-modal", "true");
  await user.click(within(screen.getByRole("dialog", { name: "Documentation" })).getByRole("button", { name: "Close documentation" }));
  expect(screen.getByRole("complementary", { name: "Sidebar" })).not.toHaveAttribute("inert");
  expect(screen.getByRole("banner")).not.toHaveAttribute("inert");
  expect(userTrigger).toHaveFocus();
});

it("disables the palette shortcut while the narrow docs modal is open", async () => {
  vi.stubGlobal("matchMedia", vi.fn(/** Supply the narrow breakpoint. */ () => ({
    matches: true,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  })));
  localStorage.clear();
  const user = userEvent.setup();
  renderShell();
  await openAccountMenu(user);
  await user.click(screen.getByRole("button", { name: "Open documentation" }));
  await user.keyboard("{Meta>}k{/Meta}");
  expect(screen.queryByRole("dialog", { name: "Command palette" })).not.toBeInTheDocument();
  await user.click(within(screen.getByRole("dialog", { name: "Documentation" })).getByRole("button", { name: "Close documentation" }));
  await user.keyboard("{Meta>}k{/Meta}");
  const palette = screen.getByRole("dialog", { name: "Command palette" });
  expect(palette).toBeVisible();
  expect(within(palette).getByText("Go to My benchmarks")).toBeVisible();
  expect(within(palette).queryByText("Go to Hub")).not.toBeInTheDocument();
});

it("names the desktop documentation toggle for its current action", async () => {
  vi.stubGlobal("matchMedia", vi.fn(/** Provide the desktop breakpoint. */ () => ({
    matches: false,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  })));
  localStorage.clear();
  const user = userEvent.setup();
  renderShell();
  await openAccountMenu(user);
  fireEvent.click(screen.getByRole("button", { name: "Open documentation" }));
  await openAccountMenu(user);
  expect(screen.getByRole("button", { name: "Close documentation", expanded: true })).toBeVisible();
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
  renderShell({ userId: "ge-alice", displayName: "Alice", email: "alice@example.com", role: "admin", canReview: true });
  await openAccountMenu(user);
  await user.click(screen.getByRole("button", { name: "Sign out" }));
  await waitFor(() => expect(queryClient.removeQueries).toHaveBeenCalled());
  expect(messages).toContainEqual({ scope: "", identity: true, purge: true });
  expect(auth.signOutAccount).toHaveBeenCalledOnce();
  auth.resolve?.();
});
