import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AppSidebar } from "@/components/app-sidebar";
import { AnalyticsConsentProvider } from "@/components/analytics-consent";
import { DocsProvider, useDocs } from "@/lib/docs-context";
import * as identityStore from "@/lib/identity-store";

import { CORE_SETTINGS_SECTIONS } from "./settings-sections";
import { CORE_SECTION_BODY, SettingsSurface, composeSectionBodies } from "./settings-surface";

const queryClient = vi.hoisted(() => ({ cancelQueries: vi.fn(async () => {}), removeQueries: vi.fn() }));
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-query")>()),
  useQueryClient: () => queryClient,
}));

const routerPush = vi.fn();
vi.mock("next/navigation", /** Mock Next.js navigation hooks for SettingsSurface. */ () => ({
  useSearchParams: /** Read the current location query string. */ () => new URLSearchParams(window.location.search),
  usePathname: /** Return the Settings route pathname. */ () => "/settings",
  useRouter: /** Return the mocked router push handler. */ () => ({ push: routerPush }),
}));

const mocks = vi.hoisted(() => ({
  useVault: vi.fn(() => ({
    resources: {},
    actions: {},
    isLoading: true,
    error: null,
  })),
  imports: vi.fn(() => <p>dataset import controls mounted</p>),
  failedRuns: vi.fn(() => <p>failed run controls mounted</p>),
  profile: vi.fn(() => <p>profile controls mounted</p>),
}));

vi.mock("./profile", () => ({ Profile: mocks.profile }));

vi.mock("@/data/hooks", () => ({ useVault: mocks.useVault }));
vi.mock("@/modules/host", /** Expose the `ui.openGuide` action the settings host hands its modules. */ () => ({
  /** Stands in for the real host: one button that fires the action the section passed down. */
  ModuleHost: ({ actions }: { actions: Record<string, (...args: string[]) => void> }) => (
    <button onClick={/** Ask for a guide as a vault row would. */ () => actions["ui.openGuide"]("settings-api-keys", "settings-api-keys-call-models")}>
      ask for the guide
    </button>
  ),
}));
vi.mock("./dataset-imports", () => ({ DatasetImports: mocks.imports }));
vi.mock("./failed-runs", () => ({ FailedRuns: mocks.failedRuns }));

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  mocks.useVault.mockReset();
  mocks.useVault.mockImplementation(/** Report the vault as still loading until a test says otherwise. */ () => ({ resources: {}, actions: {}, isLoading: true, error: null }));
  mocks.imports.mockClear();
  mocks.failedRuns.mockClear();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("SettingsSurface", () => {
  it("opens the analytics bar again from the contextual Settings sidebar", () => {
    document.cookie = "se_consent=1.deny; Path=/";
    render(
      <AnalyticsConsentProvider settings={{ gtmId: "GTM-TEST", posthogKey: null }}>
        <DocsProvider>
          <AppSidebar />
          <SettingsSurface section="profile" />
        </DocsProvider>
      </AnalyticsConsentProvider>,
    );
    expect(screen.queryByRole("button", { name: "Allow analytics" })).toBeNull();
    const choices = screen.getByRole("button", { name: "Analytics choices" });
    fireEvent.click(choices);
    expect(screen.getByRole("button", { name: "Allow analytics" })).toBeInTheDocument();
    document.cookie = "se_consent=; Max-Age=0; Path=/";
  });

  /** The settings host answers a row's `ui.openGuide` by selecting that guide and passage in the reader. */
  it("opens the guide a Credentials row asks for beside the page", () => {
    window.history.replaceState(null, "", "/settings");
    mocks.useVault.mockImplementation(/** Report the vault as loaded, so the Credentials section mounts its host. */ () => ({ resources: {}, actions: {}, isLoading: false, error: null }));

    /** Show which guide and passage the reader holds. */
    function Reader() {
      const docs = useDocs();
      return <output data-testid="reader">{docs.open ? `${docs.selectedSlug}#${docs.blockId}` : "closed"}</output>;
    }

    render(
      <DocsProvider>
        <Reader />
        <SettingsSurface section="credentials" />
      </DocsProvider>,
    );
    expect(screen.getByTestId("reader")).toHaveTextContent("closed");

    fireEvent.click(screen.getByRole("button", { name: "ask for the guide" }));

    expect(screen.getByTestId("reader")).toHaveTextContent("settings-api-keys#settings-api-keys-call-models");
  });

  it("renders Profile without a horizontal tab strip inside SettingsSurface", () => {
    render(<SettingsSurface section="profile" />);

    expect(screen.queryByRole("navigation", { name: "Settings sections" })).toBeNull();
    expect(screen.getByText("profile controls mounted")).toBeInTheDocument();
  });

  it("shows the role in the Settings sidebar without a masthead or account id", () => {
    render(
      <DocsProvider>
        <AppSidebar />
        <SettingsSurface section="profile" />
      </DocsProvider>,
    );

    expect(document.querySelector(".workspace-header")).toBeNull();
    expect(screen.getByRole("heading", { level: 1, name: "Settings" })).toHaveClass("sr-only");
    const sidebar = screen.getByRole("complementary", { name: "Sidebar" });
    expect(sidebar.querySelector('nav[aria-label="Settings sections"]')).not.toBeNull();
    expect(screen.getAllByText("contributor").length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByRole("button", { name: "Analytics choices" })).toBeNull();
    expect(document.body).not.toHaveTextContent("dev-contributor");
  });

  it("keeps credentials as the default and hides imports from non-admins", () => {
    render(
      <DocsProvider>
        <AppSidebar />
        <SettingsSurface section="credentials" />
      </DocsProvider>,
    );

    expect(screen.getByRole("link", { name: "Credentials" })).toHaveAttribute("href", "/settings");
    expect(screen.queryByRole("link", { name: "Dataset imports" })).toBeNull();
    expect(mocks.useVault).toHaveBeenCalledWith("dev-contributor", {
      credentialOptions: true,
      credentialUsage: true,
      agentRoster: true,
    });
  });

  it("shows a durable dataset-import link only to admins", () => {
    const mounted = render(
      <DocsProvider>
        <AppSidebar />
        <SettingsSurface section="credentials" />
      </DocsProvider>,
    );

    act(() => identityStore.setIdentity(identityStore.PRESETS.admin));
    mounted.rerender(
      <DocsProvider>
        <AppSidebar />
        <SettingsSurface section="credentials" />
      </DocsProvider>,
    );

    expect(screen.getByRole("link", { name: "Dataset imports" })).toHaveAttribute(
      "href",
      "/settings?section=dataset-imports",
    );
  });

  it("does not mount imports or fetch credentials for a crafted non-admin URL", () => {
    render(<SettingsSurface section="dataset-imports" />);

    expect(screen.getByText(/not available for this identity/i)).toBeInTheDocument();
    expect(mocks.imports).not.toHaveBeenCalled();
    expect(mocks.useVault).not.toHaveBeenCalled();
  });

  it("mounts imports without loading the vault for an admin", () => {
    act(() => identityStore.setIdentity(identityStore.PRESETS.admin));

    render(<SettingsSurface section="dataset-imports" />);

    expect(screen.getByText("dataset import controls mounted")).toBeInTheDocument();
    expect(mocks.imports).toHaveBeenCalledTimes(1);
    expect(mocks.useVault).not.toHaveBeenCalled();
  });

  it("links failed runs only for admins, from the sections registry", () => {
    const mounted = render(
      <DocsProvider>
        <AppSidebar />
        <SettingsSurface section="credentials" />
      </DocsProvider>,
    );
    expect(screen.queryByRole("link", { name: "Failed runs" })).toBeNull();

    act(() => identityStore.setIdentity(identityStore.PRESETS.admin));
    mounted.rerender(
      <DocsProvider>
        <AppSidebar />
        <SettingsSurface section="credentials" />
      </DocsProvider>,
    );

    expect(screen.getByRole("link", { name: "Failed runs" })).toHaveAttribute(
      "href",
      "/settings?section=failed-runs",
    );
  });

  it("does not mount the purge controls for a crafted non-admin URL", () => {
    render(<SettingsSurface section="failed-runs" />);

    expect(
      screen.getByText("Failed runs: not available for this identity."),
    ).toBeInTheDocument();
    expect(mocks.failedRuns).not.toHaveBeenCalled();
  });

  it("mounts the purge controls for an admin", () => {
    act(() => identityStore.setIdentity(identityStore.PRESETS.admin));

    render(<SettingsSurface section="failed-runs" />);

    expect(screen.getByText("failed run controls mounted")).toBeInTheDocument();
    expect(mocks.useVault).not.toHaveBeenCalled();
  });

  it("maps Settings sections to registered docs targets and focuses the real pane when revealed", /** Verify Settings follow targets and cross-section reveal focus. */ async () => {
    Element.prototype.scrollIntoView = vi.fn();
    window.history.replaceState(null, "", "/settings?section=profile");
    routerPush.mockReset();

    /** Render Docs controls for testing SettingsSurface target resolution. */
    function DocsTrigger() {
      const docs = useDocs();
      return (
        <div>
          <span data-testid="followed-target">{docs.followedTarget?.key ?? "none"}</span>
          <button onClick={/** Open the Docs dock. */ () => docs.setOpen(true)}>Open docs</button>
          <button onClick={/** Enable Docs follow mode. */ () => docs.setFollow(true)}>Enable follow</button>
          <button onClick={/** Reveal the credentials section in Settings. */ () => docs.showInApp("settings-credentials")}>Reveal credentials</button>
        </div>
      );
    }

    const mounted = render(
      <DocsProvider>
        <DocsTrigger />
        <AppSidebar />
        <SettingsSurface section="profile" />
      </DocsProvider>,
    );
    expect(document.querySelector('[data-docs-target="settings-profile"]')).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "API keys" })).toHaveAttribute(
      "data-docs-follow-target",
      "settings-api-keys",
    );

    fireEvent.click(screen.getByText("Open docs"));
    fireEvent.click(screen.getByText("Enable follow"));
    fireEvent.click(screen.getByRole("link", { name: "API keys" }));
    expect(screen.getByTestId("followed-target")).toHaveTextContent("settings-api-keys");

    fireEvent.click(screen.getByText("Reveal credentials"));
    expect(routerPush).toHaveBeenCalledWith(expect.stringContaining("/settings?section=credentials"));
    window.history.replaceState(null, "", "/settings?section=credentials");
    mounted.rerender(
      <DocsProvider>
        <DocsTrigger />
        <AppSidebar />
        <SettingsSurface section="credentials" />
      </DocsProvider>,
    );
    await waitFor(/** Wait for the revealed credentials pane to receive focus. */ () => {
      expect(document.querySelector('[data-docs-target="settings-credentials"]')).toHaveFocus();
    });
  });

  it("keeps 1:1 parity between core sections and renderers and renders mocked private extensions with audience gating", /** Verify core parity, owner access, and non-owner denial for build-time mocked extensions. */ async () => {
    const coreIds = CORE_SETTINGS_SECTIONS.map(/** Read core section id. */ (section) => section.id).sort();
    expect(Object.keys(CORE_SECTION_BODY).sort()).toEqual(coreIds);

    const privatePanel = vi.fn(/** Render the synthetic private settings panel. */ () => <p>private probe panel</p>);
    vi.resetModules();
    vi.doMock("./settings-extensions", /** Inject a synthetic private settings section. */ () => ({
      EXTRA_SETTINGS_SECTIONS: [{ id: "private-probe", label: "Private probe", audience: "owner" }],
    }));
    vi.doMock("./settings-surface-extensions", /** Inject the matching private panel renderer. */ () => ({
      EXTRA_SECTION_BODY: { "private-probe": privatePanel },
    }));
    try {
      const mockedIdentityStore = await import("@/lib/identity-store");
      const { AppSidebar: MockedSidebar } = await import("@/components/app-sidebar");
      const { DocsProvider: MockedDocsProvider } = await import("@/lib/docs-context");
      const { SettingsSurface: MockedSettingsSurface } = await import("./settings-surface");

      mockedIdentityStore.setIdentity(mockedIdentityStore.PRESETS.dev);
      render(
        <MockedDocsProvider>
          <MockedSidebar />
          <MockedSettingsSurface section="private-probe" />
        </MockedDocsProvider>,
      );
      expect(screen.getByText("Private probe: not available for this identity.")).toBeInTheDocument();
      expect(screen.queryByRole("link", { name: "Private probe" })).toBeNull();
      expect(privatePanel).not.toHaveBeenCalled();

      act(() => mockedIdentityStore.setIdentity(mockedIdentityStore.PRESETS.admin));
      expect(screen.getByRole("link", { name: "Private probe" })).toHaveAttribute("href", "/settings?section=private-probe");
      expect(screen.getByText("private probe panel")).toBeInTheDocument();
      expect(privatePanel).toHaveBeenCalledTimes(1);
    } finally {
      vi.doUnmock("./settings-extensions");
      vi.doUnmock("./settings-surface-extensions");
      vi.resetModules();
    }
  });

  it("falls back safely when section is unknown", /** Verify SettingsSurface falls back to credentials for an unrecognized section id. */ () => {
    window.history.replaceState(null, "", "/settings?section=no-such-section");
    render(
      <DocsProvider>
        <AppSidebar />
        <SettingsSurface section="no-such-section" />
      </DocsProvider>,
    );
    expect(screen.getByRole("link", { name: "Credentials" })).toHaveAttribute("aria-current", "page");
    expect(document.querySelector('[data-docs-target="settings-credentials"]')).toBeInTheDocument();
  });

  it("throws at module load when composed section bodies miss, add, or override a section id", /** Verify module-load parity check rejects missing, extra, and core-colliding renderers. */ async () => {
    vi.resetModules();
    vi.doMock("./settings-extensions", /** Inject an extra section with no renderer. */ () => ({
      EXTRA_SETTINGS_SECTIONS: [{ id: "private-probe", label: "Private probe", audience: "owner" }],
    }));
    vi.doMock("./settings-surface-extensions", /** Omit the private section renderer. */ () => ({
      EXTRA_SECTION_BODY: {},
    }));
    try {
      await expect(import("./settings-surface")).rejects.toThrow("Missing settings section body: private-probe");
    } finally {
      vi.doUnmock("./settings-extensions");
      vi.doUnmock("./settings-surface-extensions");
      vi.resetModules();
    }

    vi.doMock("./settings-extensions", /** Keep no extra sections. */ () => ({
      EXTRA_SETTINGS_SECTIONS: [],
    }));
    vi.doMock("./settings-surface-extensions", /** Inject an orphan renderer with no matching section. */ () => ({
      EXTRA_SECTION_BODY: { orphan: /** Render orphan panel. */ () => <p>orphan</p> },
    }));
    try {
      await expect(import("./settings-surface")).rejects.toThrow("Unexpected settings section body: orphan");
    } finally {
      vi.doUnmock("./settings-extensions");
      vi.doUnmock("./settings-surface-extensions");
      vi.resetModules();
    }

    vi.doMock("./settings-extensions", /** Keep no extra sections. */ () => ({
      EXTRA_SETTINGS_SECTIONS: [],
    }));
    vi.doMock("./settings-surface-extensions", /** Attempt to override a core section renderer. */ () => ({
      EXTRA_SECTION_BODY: { profile: /** Render colliding owner panel. */ () => <p>owner-only override</p> },
    }));
    try {
      await expect(import("./settings-surface")).rejects.toThrow("Duplicate settings section body: profile");
    } finally {
      vi.doUnmock("./settings-extensions");
      vi.doUnmock("./settings-surface-extensions");
      vi.resetModules();
    }

    /** Compile-time check: reject extension renderer overriding a core section id. */
    function rejectCoreBodyOverride() {
      composeSectionBodies({
        // @ts-expect-error core section renderer cannot be overwritten by an extension
        profile: /** Render colliding panel. */ () => null,
      });
    }
    void rejectCoreBodyOverride;
  });
});

it("offers a build's Usage and balance links to everyone and its Charges link to the owner", async () => {
  vi.resetModules();
  vi.doMock("./settings-extensions", () => ({
    EXTRA_SETTINGS_SECTIONS: [
      { id: "usage", label: "Usage", audience: "all" },
      { id: "charges", label: "Charges", audience: "owner" },
    ],
  }));
  try {
    const { DOCS_TARGETS, docsTargetAccessible } = await import("@/lib/docs-targets");
    const href = (key: string) => DOCS_TARGETS.find((target) => target.key === key)?.href;
    for (const key of ["settings-usage", "settings-charges-balance"]) {
      expect(href(key)).toBe("/settings?section=usage");
      expect(docsTargetAccessible(key, {})).toBe(true);
    }
    expect(href("settings-charges")).toBe("/settings?section=charges");
    expect(docsTargetAccessible("settings-charges", { isAdmin: true })).toBe(false);
    expect(docsTargetAccessible("settings-charges", { isOwner: true })).toBe(true);
  } finally {
    vi.doUnmock("./settings-extensions");
    vi.resetModules();
  }
});

it("omits documentation links for absent Settings panels, including their nested controls", async () => {
  vi.resetModules();
  vi.doMock("./settings-extensions", () => ({ EXTRA_SETTINGS_SECTIONS: [] }));
  try {
    const { DOCS_TARGETS, docsTargetAccessible } = await import("@/lib/docs-targets");
    const keys = DOCS_TARGETS.map((target) => target.key);
    for (const key of [
      "settings-organizations", "settings-organizations-create", "settings-organizations-invitations",
      "settings-organizations-members", "settings-usage", "settings-charges", "settings-charges-balance",
      "settings-people", "settings-compute-usage",
    ]) {
      expect(keys).not.toContain(key);
      expect(docsTargetAccessible(key, { isOwner: true })).toBe(false);
    }
    expect(keys).toEqual(expect.arrayContaining(["settings", "settings-credentials-add", "settings-activity", "tasks"]));
  } finally {
    vi.doUnmock("./settings-extensions");
    vi.resetModules();
  }
});
