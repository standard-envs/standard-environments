import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Identity } from "@/contracts";
import { IdentityProvider } from "@/lib/identity";
import * as identityStore from "@/lib/identity-store";

import { AppShell } from "./app-shell";

vi.mock("next/navigation", () => ({
  usePathname: () => "/tasks",
  useRouter: () => ({ push: vi.fn() }),
}));

const mocks = vi.hoisted(() => ({ useProfile: vi.fn() }));
vi.mock("@/data/profile-hooks", () => ({ useProfile: mocks.useProfile }));

const PROFILE_PENDING = { data: undefined, isSuccess: false };
const PROFILE_FAILED = { data: undefined, isSuccess: false, error: new Error("HTTP 503") };
const profileNamed = (displayName: string | null) => ({ data: { displayName }, isSuccess: true });
const NO_NAME: Identity = { userId: "ge-alice", displayName: "", role: "contributor", canReview: false };

/** The shell in fixture sign-in, or under a WorkOS-verified identity. */
function renderShell(verified?: Identity) {
  const shell = <AppShell><p>workspace</p></AppShell>;
  render(verified ? <IdentityProvider initialIdentity={verified}>{shell}</IdentityProvider> : shell);
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  mocks.useProfile.mockReset().mockReturnValue(PROFILE_PENDING);
});

describe("AppShell own name", () => {
  it.each([
    ["fixture sign-in", undefined],
    ["WorkOS sign-in", NO_NAME],
  ])("asks for a name with %s when the profile has none, and shows it once saved", (_mode, verified) => {
    mocks.useProfile.mockReturnValue(profileNamed(null));
    renderShell(verified);
    expect(screen.getByRole("link", { name: "Add your name" })).toHaveAttribute(
      "href",
      "/settings?section=profile",
    );

    cleanup();
    mocks.useProfile.mockReturnValue(profileNamed("Ada Lovelace"));
    renderShell(verified);
    expect(screen.getByRole("link", { name: "Ada Lovelace" })).toHaveAttribute(
      "href",
      "/settings?section=profile",
    );
    expect(screen.queryByText("Add your name")).not.toBeInTheDocument();
  });

  it.each([
    ["is pending", PROFILE_PENDING],
    ["failed", PROFILE_FAILED],
  ])("does not ask for a name while the profile read %s", (_state, profile) => {
    mocks.useProfile.mockReturnValue(profile);
    renderShell(NO_NAME);

    expect(screen.queryByText("Add your name")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /name/i })).not.toBeInTheDocument();
  });

  it("never prints the account id", () => {
    mocks.useProfile.mockReturnValue(profileNamed(null));
    renderShell(NO_NAME);

    expect(document.body).not.toHaveTextContent("ge-alice");
  });
});

describe("AppShell narrow-screen controls", () => {
  it("links the app brand to benchmarks while keeping Tasks available", () => {
    render(<AppShell><p>workspace</p></AppShell>);
    expect(screen.getByRole("link", { name: "general environments" })).toHaveAttribute("href", "/benchmarks");
    expect(screen.getByRole("link", { name: "Tasks" })).toHaveAttribute("href", "/tasks");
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
    expect(screen.getByText("Alice")).toBeInTheDocument();
  });
});
