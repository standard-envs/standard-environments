import { act, render, screen, waitFor } from "@testing-library/react";
import { useEffect, useState, type ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { PRESETS, setIdentity } from "@/lib/identity-store";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";

import type { CredentialPanelMeta } from "./credentials-panels";
import type { SettingsAudience } from "./settings-sections";

const vault = vi.hoisted(() => ({ state: {} as Record<string, unknown> }));
const hostDrawn = vi.hoisted(() => ({ gate: undefined as Promise<void> | undefined }));
const extensionPanels = vi.hoisted(() => ({ panels: [] as CredentialPanelMeta[] }));
vi.mock("@/data/hooks", () => ({ useVault: () => vault.state }));
vi.mock("@/lib/docs-context", () => ({ useDocs: () => ({ select: vi.fn() }) }));
vi.mock("./credentials-panels", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./credentials-panels")>();
  return {
    ...actual,
    /** Read mutable test panels without resetting module graphs. */
    get CREDENTIAL_PANELS() {
      return extensionPanels.panels;
    },
  };
});
vi.mock("@/modules/host", () => ({
  /** Draw the page's own notice for a missing servers read, else the modules. */
  ModuleHost: ({ missingResourceFallback, onModuleDrawn }: { missingResourceFallback: (missing: string[]) => ReactNode; onModuleDrawn?: () => void }) => {
    useEffect(() => {
      if (!onModuleDrawn) return;
      if (hostDrawn.gate) void hostDrawn.gate.then(onModuleDrawn);
      else onModuleDrawn();
    }, [onModuleDrawn]);
    return <>{missingResourceFallback(["endpoints"]) ?? <p>credential modules</p>}</>;
  },
}));

import { composeCredentialPanels } from "./credentials-panels";
import { CredentialsSettingsSection } from "./credentials-settings-section";

afterEach(() => {
  extensionPanels.panels = [];
  setIdentity(PRESETS.contributor);
  hostDrawn.gate = undefined;
});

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

it("waits for the credentials module to draw before sending page_load", async () => {
  const gate = Promise.withResolvers<void>();
  hostDrawn.gate = gate.promise;
  visitFresh("/settings?section=credentials");
  vault.state = answered();
  render(<CredentialsSettingsSection />);
  await screen.findByText("credential modules");
  expect(loads()).toHaveLength(0);
  await act(async () => {
    gate.resolve();
    await gate.promise;
  });
  await waitFor(() => expect(loads()).toHaveLength(1));
});

it("rejects duplicate extension panel ids in composeCredentialPanels", () => {
  const Body = /** Render synthetic panel. */ () => <p>panel</p>;
  expect(() =>
    composeCredentialPanels([
      { id: "first", audience: "all", Body },
      { id: "second", audience: "owner", Body },
    ]),
  ).not.toThrow();
  expect(() =>
    composeCredentialPanels([
      { id: "dup", audience: "all", Body },
      { id: "dup", audience: "owner", Body },
    ]),
  ).toThrow("Duplicate credential panel id: dup");
});

it.each<{ role: keyof typeof PRESETS; audience: SettingsAudience; visible: boolean }>([
  { role: "dev", audience: "owner", visible: false },
  { role: "admin", audience: "owner", visible: true },
  { role: "dev", audience: "all", visible: true },
])("gates $audience extension panel for $role without changing empty markup", ({ role, audience, visible }) => {
  vault.state = answered();
  const baseline = render(<CredentialsSettingsSection />);
  const emptyMarkup = baseline.container.innerHTML;
  baseline.unmount();

  const Body = vi.fn(/** Render panel owning its own hook state. */ () => {
    const [label] = useState(`${audience} extension panel`);
    return <p>{label}</p>;
  });
  extensionPanels.panels = [{ id: "ext-slot", audience, Body }];
  setIdentity(PRESETS[role]);

  const view = render(<CredentialsSettingsSection />);
  if (visible) {
    expect(screen.getByText(`${audience} extension panel`)).toBeInTheDocument();
    expect(Body).toHaveBeenCalledTimes(1);
  } else {
    expect(screen.queryByText(`${audience} extension panel`)).toBeNull();
    expect(view.container.innerHTML).toBe(emptyMarkup);
    expect(Body).not.toHaveBeenCalled();
  }
});

it("renders extension panels below core content and keeps them across vault loading, error, and role switches", () => {
  const OwnerBody = /** Render stateful owner panel. */ () => {
    const [label] = useState("owner extension panel");
    return <p>{label}</p>;
  };
  const GeneralBody = /** Render general panel. */ () => <p>general extension panel</p>;
  extensionPanels.panels = [
    { id: "ext-owner", audience: "owner", Body: OwnerBody },
    { id: "ext-all", audience: "all", Body: GeneralBody },
  ];
  setIdentity(PRESETS.admin);
  vault.state = answered();

  const { rerender } = render(<CredentialsSettingsSection />);
  const core = screen.getByText("credential modules");
  const ownerPanel = screen.getByText("owner extension panel");
  const allPanel = screen.getByText("general extension panel");
  expect(core.compareDocumentPosition(ownerPanel) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(core.compareDocumentPosition(allPanel) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

  act(() => setIdentity(PRESETS.dev));
  expect(screen.queryByText("owner extension panel")).toBeNull();
  expect(screen.getByText("general extension panel")).toBeInTheDocument();

  vault.state = answered({ error: new Error("Server error") });
  rerender(<CredentialsSettingsSection />);
  expect(screen.getByText(/Failed to load credentials/)).toBeInTheDocument();
  expect(screen.getByText("general extension panel")).toBeInTheDocument();

  vault.state = answered({ isLoading: true });
  rerender(<CredentialsSettingsSection />);
  expect(screen.getByText("loading credentials…")).toBeInTheDocument();
  expect(screen.getByText("general extension panel")).toBeInTheDocument();
});
