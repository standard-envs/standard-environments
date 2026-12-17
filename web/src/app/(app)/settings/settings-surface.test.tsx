import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DocsProvider, useDocs } from "@/lib/docs-context";
import * as identityStore from "@/lib/identity-store";

import { CORE_SETTINGS_SECTIONS, composeSettingsSections } from "./settings-sections";
import { CORE_SECTION_BODY, SettingsSurface, composeSectionBodies } from "./settings-surface";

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
  people: vi.fn((props: { openSignUp: boolean }) => <p data-open-sign-up={props.openSignUp}>people controls mounted</p>),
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
vi.mock("./people", () => ({ People: mocks.people }));

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  mocks.useVault.mockReset();
  mocks.useVault.mockImplementation(/** Report the vault as still loading until a test says otherwise. */ () => ({ resources: {}, actions: {}, isLoading: true, error: null }));
  mocks.imports.mockClear();
  mocks.failedRuns.mockClear();
  mocks.people.mockClear();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("SettingsSurface", () => {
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

  it("links Profile for a contributor and mounts it", () => {
    render(<SettingsSurface section="profile" />);

    expect(screen.getByRole("link", { name: "Profile" })).toHaveAttribute(
      "href",
      "/settings?section=profile",
    );
    expect(screen.getByText("profile controls mounted")).toBeInTheDocument();
  });

  it("heads the page with the role label and no name, never the account id", () => {
    render(<SettingsSurface section="profile" />);

    const header = screen.getByRole("heading", { name: "Settings" }).closest("header")!;
    expect(header).toHaveTextContent("contributor");
    expect(header).not.toHaveTextContent("Dev Contributor");
    expect(header).not.toHaveTextContent("Unnamed");
    expect(document.body).not.toHaveTextContent("dev-contributor");
  });

  it("keeps credentials as the default and hides imports from non-admins", () => {
    render(<SettingsSurface section="credentials" />, { wrapper: DocsProvider });

    expect(screen.getByRole("link", { name: "Credentials" })).toHaveAttribute(
      "href",
      "/settings",
    );
    expect(screen.queryByRole("link", { name: "Dataset imports" })).toBeNull();
    expect(mocks.useVault).toHaveBeenCalledWith("dev-contributor", {
      credentialOptions: true,
      credentialUsage: true,
      agentRoster: true,
    });
  });

  it("shows a durable dataset-import link only to admins", () => {
    const mounted = render(<SettingsSurface section="credentials" />, { wrapper: DocsProvider });

    act(() => identityStore.setIdentity(identityStore.PRESETS.admin));
    mounted.rerender(<SettingsSurface section="credentials" />);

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
    const mounted = render(<SettingsSurface section="credentials" />, { wrapper: DocsProvider });
    expect(screen.queryByRole("link", { name: "Failed runs" })).toBeNull();

    act(() => identityStore.setIdentity(identityStore.PRESETS.admin));
    mounted.rerender(<SettingsSurface section="credentials" />);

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

  it("links People for the owner alone; a dev keeps the admin sections", () => {
    act(() => identityStore.setIdentity(identityStore.PRESETS.dev));
    const mounted = render(<SettingsSurface section="credentials" />, { wrapper: DocsProvider });
    expect(screen.queryByRole("link", { name: "People" })).toBeNull();
    expect(screen.getByRole("link", { name: "Failed runs" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Dataset imports" })).toBeInTheDocument();

    act(() => identityStore.setIdentity(identityStore.PRESETS.admin));
    mounted.rerender(<SettingsSurface section="credentials" />);

    expect(screen.getByRole("link", { name: "People" })).toHaveAttribute(
      "href",
      "/settings?section=people",
    );
  });

  it("does not mount People for a dev who crafts the URL", () => {
    act(() => identityStore.setIdentity(identityStore.PRESETS.dev));

    render(<SettingsSurface section="people" />);

    expect(screen.getByText("People: not available for this identity.")).toBeInTheDocument();
    expect(mocks.people).not.toHaveBeenCalled();
  });

  it("passes the deployment's sign-up policy to People", () => {
    act(() => identityStore.setIdentity(identityStore.PRESETS.admin));
    const mounted = render(<SettingsSurface section="people" openSignUp />);
    expect(mocks.people.mock.calls[0][0]).toEqual({ openSignUp: true });
    mounted.rerender(<SettingsSurface section="people" openSignUp={false} />);
    expect(mocks.people.mock.lastCall?.[0]).toEqual({ openSignUp: false });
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
        <SettingsSurface section="credentials" />
      </DocsProvider>,
    );
    await waitFor(/** Wait for the revealed credentials pane to receive focus. */ () => {
      expect(document.querySelector('[data-docs-target="settings-credentials"]')).toHaveFocus();
    });
  });

  it("keeps 1:1 parity between core sections and renderers and renders composed private sections with audience gating", /** Verify core parity, owner access, and non-owner denial for a composed private section. */ () => {
    const coreIds = CORE_SETTINGS_SECTIONS.map(/** Read core section id. */ (section) => section.id).sort();
    expect(Object.keys(CORE_SECTION_BODY).sort()).toEqual(coreIds);

    const privateSections = composeSettingsSections([
      { id: "private-probe", label: "Private probe", audience: "owner" },
    ] as const);
    const privatePanel = vi.fn(/** Render the synthetic private settings panel. */ () => <p>private probe panel</p>);
    const privateBodies = composeSectionBodies({ "private-probe": privatePanel });

    act(() => identityStore.setIdentity(identityStore.PRESETS.dev));
    render(<SettingsSurface section="private-probe" sections={privateSections} bodies={privateBodies} />);
    expect(screen.getByText("Private probe: not available for this identity.")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Private probe" })).toBeNull();
    expect(privatePanel).not.toHaveBeenCalled();

    act(() => identityStore.setIdentity(identityStore.PRESETS.admin));
    expect(screen.getByRole("link", { name: "Private probe" })).toHaveAttribute("href", "/settings?section=private-probe");
    expect(screen.getByText("private probe panel")).toBeInTheDocument();
    expect(privatePanel).toHaveBeenCalledTimes(1);
  });

  it("falls back safely when section is unknown or absent from a custom sections list", /** Verify SettingsSurface never crashes when section is missing from sections. */ () => {
    render(<SettingsSurface section="no-such-section" />, { wrapper: DocsProvider });
    expect(screen.getByRole("link", { name: "Credentials" })).toHaveAttribute("aria-current", "page");

    const customSections = [
      { id: "custom-billing", label: "Custom billing", audience: "all" as const },
    ] as const;
    const customBodies = {
      "custom-billing": /** Render the custom fallback panel. */ () => <p>custom billing panel</p>,
    };
    render(<SettingsSurface section="missing-id" sections={customSections} bodies={customBodies} />);
    expect(screen.getByRole("link", { name: "Custom billing" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByText("custom billing panel")).toBeInTheDocument();

    render(<SettingsSurface section="missing-id" sections={[]} bodies={{}} />);
  });

  it("keeps core renderers authoritative if a cast extension collides with a core section id", /** Verify runtime precedence keeps core panel over a colliding owner-only extension renderer. */ () => {
    const ownerOnlyPanel = vi.fn(/** Render a colliding owner-only extension panel. */ () => <p>owner-only override</p>);
    const collidingBodies = composeSectionBodies(
      { profile: ownerOnlyPanel } as unknown as Record<string, (openSignUp: boolean) => React.ReactNode>,
    );
    const collidingSections = [
      ...CORE_SETTINGS_SECTIONS,
      { id: "profile", label: "Owner profile", audience: "owner" as const },
    ];

    render(<SettingsSurface section="profile" sections={collidingSections} bodies={collidingBodies} />);
    expect(screen.getByText("profile controls mounted")).toBeInTheDocument();
    expect(screen.queryByText("owner-only override")).toBeNull();
    expect(ownerOnlyPanel).not.toHaveBeenCalled();

    /** Compile-time check: reject extension renderer overriding a core section id. */
    function rejectCoreBodyOverride() {
      composeSectionBodies({
        // @ts-expect-error core section renderer cannot be overwritten by an extension
        profile: ownerOnlyPanel,
      });
    }
    void rejectCoreBodyOverride;
  });
});
