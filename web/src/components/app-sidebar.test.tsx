import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  isWorkflowRoundPath,
  workflowRoundHref,
} from "@/app/(app)/tasks/workflows/workflow-addresses";
import TraceGroupPage from "@/app/(app)/tasks/traces/[groupId]/page";
import { AnalyticsConsentProvider } from "@/components/analytics-consent";
import type { UserMenuHeaderSlotProps } from "@/components/user-profile-menu";
import { DocsProvider } from "@/lib/docs-context";
import * as identityStore from "@/lib/identity-store";
import { activeWorkflowsSection } from "@/lib/nav";

const navState = vi.hoisted(() => ({ pathname: "/tasks", search: "" }));
const queryClient = vi.hoisted(() => ({ cancelQueries: vi.fn(async () => {}), removeQueries: vi.fn() }));

vi.mock("next/navigation", /** Provide reactive pathname and search params for sidebar tests. */ () => ({
  usePathname: () => navState.pathname,
  useSearchParams: () => new URLSearchParams(navState.search),
  useRouter: () => ({ push: vi.fn() }),
}));
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-query")>()),
  useQueryClient: () => queryClient,
}));
vi.mock("@/app/(app)/tasks/traces/[groupId]/trace-group", () => ({
  TraceGroupView: ({ groupId }: { groupId: string }) => <div data-testid="trace-group">{groupId}</div>,
}));

import { AppSidebar, groupSettingsSections } from "./app-sidebar";

const WF = "f0000000-0000-4000-8000-000000000001";

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  navState.pathname = "/tasks";
  navState.search = "";
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("AppSidebar navigation", () => {
  it("renders Workspace and Explore links with Follow targets and zero sidebar counts", () => {
    render(
      <DocsProvider>
        <AppSidebar />
      </DocsProvider>,
    );

    const sidebar = screen.getByRole("complementary", { name: "Sidebar" });
    const nav = within(sidebar).getByRole("navigation", { name: "Main navigation" });
    expect(within(nav).getByText("Workspace")).toBeVisible();
    expect(within(nav).getByText("Explore")).toBeVisible();

    const follow = (name: string) => within(nav).getByRole("link", { name }).getAttribute("data-docs-follow-target");
    expect(follow("My benchmarks")).toBe("tasks-custom-benchmarks");
    expect(follow("Tasks")).toBe("tasks-table");
    expect(follow("Evals")).toBe("tasks-evals");
    expect(follow("Eval library")).toBe("tasks-eval-library");
    expect(follow("EDD")).toBe("tasks-edd");
    expect(follow("Eval planner")).toBe("tasks-eval-planner");
    expect(follow("Workflows")).toBe("tasks-agent-traces");
    expect(follow("Refinements")).toBe("tasks-refinements");

    expect(within(nav).getByRole("link", { name: "My benchmarks" })).toHaveAttribute("aria-current", "page");
    expect(within(nav).getByRole("link", { name: "My benchmarks" })).not.toHaveTextContent(/\d/);
    expect(within(nav).getByRole("link", { name: "Tasks" })).not.toHaveTextContent(/\d/);
    expect(within(nav).getByRole("link", { name: "Benchmarks" })).toHaveAttribute("href", "/benchmarks");
    expect(within(nav).getByRole("link", { name: "Harnesses" })).toHaveAttribute("href", "/harnesses");
    expect(within(nav).getByRole("link", { name: "MCP" })).toHaveAttribute("href", "/mcp");
    expect(within(nav).getByRole("link", { name: "Campaigns" })).toHaveAttribute("href", "/campaigns");
    expect(within(nav).queryByRole("link", { name: "Hub" })).toBeNull();
    expect(within(nav).queryByRole("link", { name: "Settings" })).toBeNull();
  });

  it("highlights Eval planner after EDD on a draft link", () => {
    navState.search = "section=eval-planner&plan=checkout&view=plan";
    render(<DocsProvider><AppSidebar /></DocsProvider>);

    const nav = within(screen.getByRole("navigation", { name: "Main navigation" }));
    const planner = nav.getByRole("link", { name: "Eval planner" });
    expect(nav.getByRole("link", { name: "EDD" }).nextElementSibling).toBe(planner);
    expect(planner).toHaveAttribute("href", "/tasks?section=eval-planner");
    expect(planner).toHaveAttribute("aria-current", "page");
    expect(planner).toHaveTextContent(/^Eval planner$/);
  });

  it.each([
    [`/tasks/workflows/${WF}`, "", "workflows"],
    [`/tasks/workflows/${WF}`, "view=log", "workflows"],
    [`/tasks/workflows/${WF}/lanes/web`, "", "workflows"],
    [`/tasks/workflows/${WF}/runs/run-1`, "session=s1", "workflows"],
    [`/tasks/workflows/${WF}/rounds/r1`, "", "workflows"],
    [`/tasks/workflows/${WF}/rounds/r1`, "from=refinements", "refinements"],
    [`/tasks/workflows/${WF}/rounds/r1`, "from=other", "workflows"],
    [`/tasks/workflows/${WF}/rounds/r1`, "from=refinements&from=refinements", "workflows"],
    [`/tasks/workflows/${WF}/rounds/r1`, "from=refinements&from=other", "workflows"],
    [`/tasks/workflows/${WF}/rounds/r1/eval`, "from=refinements", "workflows"],
    [`/tasks/workflows/${WF}/settings`, "lane=web", "workflows"],
    [`/tasks/workflows/${WF}/refine`, "", "workflows"],
  ])("highlights %s?%s as %s in the persistent sidebar", (pathname, search, expected) => {
    expect(activeWorkflowsSection(pathname, new URLSearchParams(search).getAll("from"))).toBe(expected);
    navState.pathname = pathname;
    navState.search = search;
    render(
      <DocsProvider>
        <AppSidebar />
      </DocsProvider>,
    );
    const nav = within(screen.getByRole("complementary", { name: "Sidebar" })).getByRole("navigation", { name: "Main navigation" });
    const activeLabel = expected === "refinements" ? "Refinements" : "Workflows";
    const otherLabel = expected === "refinements" ? "Workflows" : "Refinements";
    expect(within(nav).getByRole("link", { name: activeLabel })).toHaveAttribute("aria-current", "page");
    expect(within(nav).getByRole("link", { name: otherLabel })).not.toHaveAttribute("aria-current");
  });

  it("keeps isWorkflowRoundPath in sync with workflowRoundHref", () => {
    expect(isWorkflowRoundPath(workflowRoundHref(WF, "r1"))).toBe(true);
    expect(isWorkflowRoundPath(`${workflowRoundHref(WF, "r1")}/`)).toBe(true);
    expect(isWorkflowRoundPath(`${workflowRoundHref(WF, "r1")}/eval`)).toBe(false);
  });

  it("renders TraceGroupPage without a duplicate Hub rail and highlights Workflows in the persistent sidebar", async () => {
    navState.pathname = "/tasks/traces/g-1";
    const page = await TraceGroupPage({ params: Promise.resolve({ groupId: "g-1" }) });
    render(
      <DocsProvider>
        <AppSidebar />
        {page}
      </DocsProvider>,
    );
    expect(screen.queryByRole("navigation", { name: "Hub sections" })).toBeNull();
    const nav = within(screen.getByRole("complementary", { name: "Sidebar" })).getByRole("navigation", { name: "Main navigation" });
    expect(within(nav).getByRole("link", { name: "Workflows" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByTestId("trace-group")).toHaveTextContent("g-1");
  });

  it("switches to contextual Settings sidebar mode on /settings with grouped sections and Back link", () => {
    navState.pathname = "/benchmarks";
    navState.search = "";
    const view = render(
      <DocsProvider>
        <AppSidebar />
      </DocsProvider>,
    );

    navState.pathname = "/settings";
    navState.search = "section=plugins";
    view.rerender(
      <DocsProvider>
        <AppSidebar />
      </DocsProvider>,
    );

    const sidebar = screen.getByRole("complementary", { name: "Sidebar" });
    expect(within(sidebar).getByRole("link", { name: "Back" })).toHaveAttribute("href", "/benchmarks");
    const nav = within(sidebar).getByRole("navigation", { name: "Settings sections" });
    expect(within(nav).getByText("Account")).toBeVisible();
    expect(within(nav).getByText("Workspace")).toBeVisible();
    expect(within(nav).queryByText("Administration")).toBeNull();
    expect(within(nav).getByRole("link", { name: "Plugins" })).toHaveAttribute("aria-current", "page");
    expect(within(nav).getByRole("link", { name: "Plugins" })).toHaveAttribute("data-docs-follow-target", "settings-plugins");
    expect(within(sidebar).getAllByText("contributor").length).toBeGreaterThanOrEqual(1);
  });

  it("opens and closes the mobile navigation drawer with the same sidebar tree and on external route changes", async () => {
    const user = userEvent.setup();
    const view = render(
      <DocsProvider>
        <AppSidebar />
      </DocsProvider>,
    );
    const openButton = screen.getByRole("button", { name: "Open navigation" });
    await user.click(openButton);
    const drawer = screen.getByRole("dialog", { name: "Navigation" });
    expect(within(drawer).getByRole("link", { name: "My benchmarks" })).toBeVisible();
    await user.click(within(drawer).getByRole("button", { name: "Close navigation" }));
    expect(screen.queryByRole("dialog", { name: "Navigation" })).not.toBeInTheDocument();

    // External navigation (e.g. browser Back or Docs Follow) closes an open mobile drawer.
    await user.click(openButton);
    expect(screen.getByRole("dialog", { name: "Navigation" })).toBeVisible();
    navState.pathname = "/benchmarks";
    navState.search = "";
    view.rerender(
      <DocsProvider>
        <AppSidebar />
      </DocsProvider>,
    );
    expect(screen.queryByRole("dialog", { name: "Navigation" })).not.toBeInTheDocument();
  });

  it("closes the mobile navigation drawer when Analytics choices opens the consent bar on /settings", async () => {
    document.cookie = "se_consent=1.deny; Path=/";
    navState.pathname = "/settings";
    navState.search = "section=profile";
    const user = userEvent.setup();
    try {
      render(
        <AnalyticsConsentProvider settings={{ gtmId: "GTM-TEST", posthogKey: null }}>
          <DocsProvider>
            <AppSidebar />
          </DocsProvider>
        </AnalyticsConsentProvider>,
      );
      const openNav = screen.getByRole("button", { name: "Open navigation" });
      await user.click(openNav);
      const drawer = screen.getByRole("dialog", { name: "Navigation" });
      await user.click(within(drawer).getByRole("button", { name: "Analytics choices" }));
      expect(screen.queryByRole("dialog", { name: "Navigation" })).not.toBeInTheDocument();
      const allowButton = screen.getByRole("button", { name: "Allow analytics" });
      expect(allowButton).toBeVisible();
      await user.click(allowButton);
      expect(screen.queryByRole("region", { name: "Analytics choices" })).not.toBeInTheDocument();
      expect(openNav).toHaveFocus();
    } finally {
      document.cookie = "se_consent=; Max-Age=0; Path=/";
    }
  });

  it("renders deployment section children and user menu extension slots with audience gating", async () => {
    vi.resetModules();
    vi.doMock("@/app/(app)/tasks/tasks-extensions", () => ({
      EXTRA_TASKS_SECTIONS: [
        {
          id: "sandboxes",
          label: "Agent Control Plane",
          audience: "owner",
          docsFollowTarget: "sandboxes-home",
          children: [
            { id: "sandboxes", label: "Sandboxes", href: "/tasks?section=sandboxes", docsFollowTarget: "sandboxes-home" },
            { id: "mcp", label: "MCP Connections", tab: "mcp", href: "/tasks?section=sandboxes&tab=mcp", docsFollowTarget: "sandboxes-mcp" },
          ],
        },
      ],
    }));
    vi.doMock("@/components/shell-footer-extensions", () => ({
      EXTRA_USER_MENU_HEADER_SLOTS: [
        /** Mocked hosted balance header slot inside the popover. */
        function MockBalanceHeader() {
          return <div data-testid="popover-balance">Balance $19.88</div>;
        },
      ],
      EXTRA_USER_MENU_ITEMS: [
        { id: "organizations", label: "Organizations", href: "/settings?section=organizations" },
      ],
    }));
    try {
      const { AppSidebar: MockedSidebar } = await import("./app-sidebar");
      const { DocsProvider: MockedDocs } = await import("@/lib/docs-context");
      const { IdentityProvider: MockedIdentityProvider } = await import("@/lib/identity");
      navState.pathname = "/tasks";
      navState.search = "section=sandboxes&tab=mcp";

      const user = userEvent.setup();
      render(
        <MockedIdentityProvider initialIdentity={identityStore.PRESETS.admin}>
          <MockedDocs>
            <MockedSidebar />
          </MockedDocs>
        </MockedIdentityProvider>,
      );

      const sidebar = screen.getByRole("complementary", { name: "Sidebar" });
      const nav = within(sidebar).getByRole("navigation", { name: "Main navigation" });
      expect(within(nav).getByText("Agent Control Plane")).toBeVisible();
      expect(within(nav).getByRole("link", { name: "Sandboxes" })).toHaveAttribute("data-docs-follow-target", "sandboxes-home");
      expect(within(nav).getByRole("link", { name: "MCP Connections" })).toHaveAttribute("aria-current", "page");
      expect(within(nav).getByRole("link", { name: "MCP Connections" })).toHaveAttribute("data-docs-follow-target", "sandboxes-mcp");

      // Balance header slot stays inside the popover, never pinned outside in the sidebar footer.
      expect(screen.queryByTestId("popover-balance")).toBeNull();
      const trigger = sidebar.querySelector<HTMLButtonElement>("[data-user-menu-trigger]")!;
      await user.click(trigger);
      const dialog = screen.getByRole("dialog", { name: "Account menu" });
      expect(within(dialog).getByTestId("popover-balance")).toHaveTextContent("Balance $19.88");
      expect(within(dialog).getByRole("link", { name: "Organizations" })).toHaveAttribute("href", "/settings?section=organizations");
    } finally {
      vi.doUnmock("@/app/(app)/tasks/tasks-extensions");
      vi.doUnmock("@/components/shell-footer-extensions");
      vi.resetModules();
    }
  });

  it.each(["mobile", "desktop"])("dismisses the %s account menu and enclosing drawer on same-page header navigation", async (layout) => {
    vi.resetModules();
    /** Activate a deployment action without changing the current URL. */
    function BalanceHeader({ onNavigate }: UserMenuHeaderSlotProps) {
      return <button type="button" onClick={onNavigate}>Balance</button>;
    }
    vi.doMock("@/components/shell-footer-extensions", () => ({
      EXTRA_USER_MENU_HEADER_SLOTS: [BalanceHeader],
      EXTRA_USER_MENU_ITEMS: [],
    }));
    try {
      const { AppSidebar: MockedSidebar } = await import("./app-sidebar");
      const { DocsProvider: MockedDocs } = await import("@/lib/docs-context");
      navState.pathname = "/settings";
      navState.search = "section=usage";
      const user = userEvent.setup();
      render(<MockedDocs><MockedSidebar /></MockedDocs>);

      const mobile = layout === "mobile";
      if (mobile) await user.click(screen.getByRole("button", { name: "Open navigation" }));
      const sidebar = mobile
        ? screen.getByRole("dialog", { name: "Navigation" })
        : screen.getByRole("complementary", { name: "Sidebar" });
      await user.click(sidebar.querySelector<HTMLButtonElement>("[data-user-menu-trigger]")!);
      const menu = screen.getByRole("dialog", { name: "Account menu" });
      await user.click(within(menu).getByRole("button", { name: "Balance" }));
      expect(menu).not.toBeInTheDocument();
      if (mobile) expect(sidebar).not.toBeInTheDocument();
    } finally {
      vi.doUnmock("@/components/shell-footer-extensions");
      vi.resetModules();
    }
  });

  it("supports ReactNode menu details and hides empty header slot wrappers and separators", async () => {
    vi.resetModules();
    /** Header slot that renders nothing for viewers without a balance row. */
    function EmptyHeaderSlot() {
      return null;
    }
    vi.doMock("@/components/shell-footer-extensions", () => ({
      EXTRA_USER_MENU_HEADER_SLOTS: [EmptyHeaderSlot],
      EXTRA_USER_MENU_ITEMS: [
        {
          id: "organizations",
          label: "Organizations",
          href: "/settings?section=organizations",
          icon: <span data-testid="org-icon" aria-hidden="true" />,
          detail: <strong data-testid="org-detail">Acme</strong>,
        },
      ],
    }));
    try {
      const { AppSidebar: MockedSidebar } = await import("./app-sidebar");
      const { DocsProvider: MockedDocs } = await import("@/lib/docs-context");
      const { IdentityProvider: MockedIdentityProvider } = await import("@/lib/identity");
      const user = userEvent.setup();
      render(
        <MockedIdentityProvider initialIdentity={identityStore.PRESETS.admin}>
          <MockedDocs>
            <MockedSidebar />
          </MockedDocs>
        </MockedIdentityProvider>,
      );

      const sidebar = screen.getByRole("complementary", { name: "Sidebar" });
      await user.click(sidebar.querySelector<HTMLButtonElement>("[data-user-menu-trigger]")!);
      const dialog = screen.getByRole("dialog", { name: "Account menu" });
      const headerWrap = dialog.querySelector("div.peer.empty\\:hidden");
      expect(headerWrap).not.toBeNull();
      expect(headerWrap).toBeEmptyDOMElement();
      expect(headerWrap?.nextElementSibling).toHaveClass("peer-empty:hidden");
      expect(within(dialog).getByTestId("org-icon")).toBeInTheDocument();
      const detail = within(dialog).getByTestId("org-detail");
      expect(detail).toHaveTextContent("Acme");
      expect(detail.parentElement).toHaveClass("empty:hidden");
    } finally {
      vi.doUnmock("@/components/shell-footer-extensions");
      vi.resetModules();
    }
  });

  it("classifies custom Settings groups and Explore nav items from registry metadata", async () => {
    const grouped = groupSettingsSections([
      { id: "custom-account", label: "Sessions", audience: "all", group: "account" },
      { id: "custom-workspace", label: "Billing", audience: "write" },
      { id: "custom-admin", label: "Audit", audience: "admin" },
    ]);
    expect(grouped.map(/** Extract group headings and section ids. */ (g) => [g.heading, g.items.map((s) => s.id)])).toEqual([
      ["Account", ["custom-account"]],
      ["Workspace", ["custom-workspace"]],
      ["Administration", ["custom-admin"]],
    ]);

    vi.resetModules();
    vi.doMock("@/lib/nav-extensions", () => ({
      EXTRA_NAV_ITEMS: [
        {
          href: "/catalog",
          label: "Catalog",
          group: "explore" as const,
          aliases: ["/legacy-catalog"],
          visible: /** Always show the test Explore route. */ () => true,
        },
      ],
    }));
    try {
      const { AppSidebar: MockedSidebar } = await import("./app-sidebar");
      const { DocsProvider: MockedDocs } = await import("@/lib/docs-context");
      const { IdentityProvider: MockedIdentityProvider } = await import("@/lib/identity");
      navState.pathname = "/legacy-catalog/item-1";
      navState.search = "";
      render(
        <MockedIdentityProvider initialIdentity={identityStore.PRESETS.contributor}>
          <MockedDocs>
            <MockedSidebar />
          </MockedDocs>
        </MockedIdentityProvider>,
      );
      const nav = within(screen.getByRole("complementary", { name: "Sidebar" })).getByRole("navigation", { name: "Main navigation" });
      const exploreGroup = within(nav).getByText("Explore").parentElement!;
      expect(within(exploreGroup).getByRole("link", { name: "Catalog" })).toHaveAttribute("aria-current", "page");
    } finally {
      vi.doUnmock("@/lib/nav-extensions");
      vi.resetModules();
    }
  });
});
