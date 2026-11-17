import { render, screen, waitFor } from "@testing-library/react";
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
