import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DocsProvider, useDocs } from "@/lib/docs-context";
import * as identityStore from "@/lib/identity-store";

import { SettingsSurface } from "./settings-surface";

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
  people: vi.fn(() => <p>people controls mounted</p>),
  profile: vi.fn(() => <p>profile controls mounted</p>),
}));

vi.mock("./profile", () => ({ Profile: mocks.profile }));

vi.mock("@/data/hooks", () => ({ useVault: mocks.useVault }));
vi.mock("./dataset-imports", () => ({ DatasetImports: mocks.imports }));
vi.mock("./failed-runs", () => ({ FailedRuns: mocks.failedRuns }));
vi.mock("./people", () => ({ People: mocks.people }));

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  mocks.useVault.mockClear();
  mocks.imports.mockClear();
  mocks.failedRuns.mockClear();
  mocks.people.mockClear();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("SettingsSurface", () => {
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
    render(<SettingsSurface section="credentials" />);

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
    const mounted = render(<SettingsSurface section="credentials" />);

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
    const mounted = render(<SettingsSurface section="credentials" />);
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
    const mounted = render(<SettingsSurface section="credentials" />);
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
});
