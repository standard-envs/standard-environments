import { act, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { expect, it, vi } from "vitest";

import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";

const vault = vi.hoisted(() => ({ state: {} as Record<string, unknown> }));
vi.mock("@/data/hooks", () => ({ useVault: () => vault.state }));
vi.mock("@/lib/docs-context", () => ({ useDocs: () => ({ select: vi.fn() }) }));
vi.mock("@/modules/host", () => ({
  /** Draw the page's own notice for a missing servers read, else the modules. */
  ModuleHost: ({ missingResourceFallback }: { missingResourceFallback: (missing: string[]) => ReactNode }) => (
    <>{missingResourceFallback(["endpoints"]) ?? <p>credential modules</p>}</>
  ),
}));

import { CredentialsSettingsSection } from "./credentials-settings-section";

/** What `useVault` returns once both reads have answered; each row changes the fields it names. */
function answered(overrides: Record<string, unknown> = {}) {
  return {
    resources: {},
    actions: {},
    isLoading: false,
    error: null,
    endpointsLoading: false,
    endpointsError: null,
    credentialUsageError: null,
    ...overrides,
  };
}

/** How each row of the shared mark table puts the vault's two reads in their states. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "credentials read failed": async () => {
    vault.state = answered({ error: new Error("Server error") });
    render(<CredentialsSettingsSection />);
    await screen.findByText(/Failed to load credentials/);
  },
  "credentials loading": async () => {
    vault.state = answered({ isLoading: true });
    render(<CredentialsSettingsSection />);
    await screen.findByText("loading credentials…");
  },
  "self-hosted servers loading": async () => {
    vault.state = answered({ endpointsLoading: true });
    render(<CredentialsSettingsSection />);
    await screen.findByText("loading credentials…");
  },
  "self-hosted servers read failed": async () => {
    vault.state = answered({ endpointsError: new Error("Server error") });
    render(<CredentialsSettingsSection />);
    await screen.findByText(/Failed to load self-hosted servers/);
  },
  "saved usage read failed": async () => {
    vault.state = answered({ credentialUsageError: new Error("Server error") });
    render(<CredentialsSettingsSection />);
    await screen.findByText(/Saved usage answers failed to load/);
  },
  "credentials and servers read": async () => {
    vault.state = answered();
    render(<CredentialsSettingsSection />);
    await screen.findByText("credential modules");
  },
};

it("has an arrangement for every settings-credentials row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("settings-credentials").map((row) => row.state).sort());
});

it.each(markCases("settings-credentials"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/settings?section=credentials");
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});

it("renders audience-gated extension panels below core content and outside loading/error states without changing empty markup", /** Verify extension slot gating, failure/loading persistence, and unchanged core markup when empty. */ async () => {
  vault.state = answered();
  const baseline = render(<CredentialsSettingsSection />);
  const emptyMarkup = baseline.container.innerHTML;
  baseline.unmount();

  const ownerRender = vi.fn(/** Render synthetic owner panel. */ () => <p>owner extension panel</p>);
  const allRender = vi.fn(/** Render synthetic general panel. */ () => <p>general extension panel</p>);
  let currentIdentityStore: typeof import("@/lib/identity-store") | undefined;

  try {
    vi.resetModules();
    vi.doMock("./credentials-extensions", /** Inject one owner-only panel. */ () => ({
      EXTRA_CREDENTIAL_PANELS: [{ id: "ext-owner", audience: "owner", render: ownerRender }],
    }));
    currentIdentityStore = await import("@/lib/identity-store");
    const { CredentialsSettingsSection: OwnerOnlySection } = await import("./credentials-settings-section");
    act(() => currentIdentityStore!.setIdentity(currentIdentityStore!.PRESETS.dev));
    const hiddenView = render(<OwnerOnlySection />);
    expect(hiddenView.container.innerHTML).toBe(emptyMarkup);
    expect(ownerRender).not.toHaveBeenCalled();
    hiddenView.unmount();

    vi.resetModules();
    vi.doMock("./credentials-extensions", /** Inject owner and general panels. */ () => ({
      EXTRA_CREDENTIAL_PANELS: [
        { id: "ext-owner", audience: "owner", render: ownerRender },
        { id: "ext-all", audience: "all", render: allRender },
      ],
    }));
    currentIdentityStore = await import("@/lib/identity-store");
    const { CredentialsSettingsSection: MixedSection } = await import("./credentials-settings-section");

    act(() => currentIdentityStore!.setIdentity(currentIdentityStore!.PRESETS.dev));
    const devView = render(<MixedSection />);
    expect(screen.queryByText("owner extension panel")).toBeNull();
    expect(screen.getByText("general extension panel")).toBeInTheDocument();
    expect(ownerRender).not.toHaveBeenCalled();
    devView.unmount();

    act(() => currentIdentityStore!.setIdentity(currentIdentityStore!.PRESETS.admin));
    const adminView = render(<MixedSection />);
    const core = screen.getByText("credential modules");
    const ownerPanel = screen.getByText("owner extension panel");
    const allPanel = screen.getByText("general extension panel");
    expect(core.compareDocumentPosition(ownerPanel) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(core.compareDocumentPosition(allPanel) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    adminView.unmount();

    vault.state = answered({ error: new Error("Server error") });
    const errorView = render(<MixedSection />);
    expect(screen.getByText(/Failed to load credentials/)).toBeInTheDocument();
    expect(screen.getByText("owner extension panel")).toBeInTheDocument();
    expect(screen.getByText("general extension panel")).toBeInTheDocument();
    errorView.unmount();

    vault.state = answered({ isLoading: true });
    const loadingView = render(<MixedSection />);
    expect(screen.getByText("loading credentials…")).toBeInTheDocument();
    expect(screen.getByText("owner extension panel")).toBeInTheDocument();
    expect(screen.getByText("general extension panel")).toBeInTheDocument();
    loadingView.unmount();

    vi.resetModules();
    vi.doMock("./credentials-extensions", /** Inject duplicate panel ids. */ () => ({
      EXTRA_CREDENTIAL_PANELS: [
        { id: "dup", audience: "all", render: allRender },
        { id: "dup", audience: "owner", render: ownerRender },
      ],
    }));
    await expect(import("./credentials-settings-section")).rejects.toThrow("Duplicate credential panel id: dup");
  } finally {
    currentIdentityStore?.setIdentity(currentIdentityStore.PRESETS.contributor);
    vi.doUnmock("./credentials-extensions");
    vi.resetModules();
  }
});
