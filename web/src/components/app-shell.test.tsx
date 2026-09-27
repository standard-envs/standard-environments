import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Identity } from "@/contracts";
import { IdentityProvider, VISITOR } from "@/lib/identity";
import * as identityStore from "@/lib/identity-store";

import { AppShell } from "./app-shell";

vi.mock("next/navigation", () => ({
  usePathname: () => "/tasks",
  useRouter: () => ({ push: vi.fn() }),
}));

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

describe("AppShell narrow-screen controls", () => {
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

describe("AppShell for a visitor", () => {
  it("offers sign-in and sends every page but Benchmarks through it", () => {
    render(
      <IdentityProvider initialIdentity={VISITOR}>
        <AppShell><p>workspace</p></AppShell>
      </IdentityProvider>,
    );

    expect(screen.getByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/auth/sign-in?returnTo=%2Ftasks");
    expect(screen.getByRole("link", { name: "Benchmarks" })).toHaveAttribute("href", "/benchmarks");
    expect(screen.getByRole("link", { name: "Tasks" })).toHaveAttribute("href", "/auth/sign-in?returnTo=%2Ftasks");
    expect(screen.getByRole("link", { name: "Runs" })).toHaveAttribute("href", "/auth/sign-in?returnTo=%2Fruns");
    expect(screen.queryByRole("button", { name: "Sign out" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Review" })).toBeNull();
  });

  it("takes a visitor's logo click to the benchmarks, not a private page", () => {
    render(
      <IdentityProvider initialIdentity={VISITOR}>
        <AppShell><p>workspace</p></AppShell>
      </IdentityProvider>,
    );

    expect(screen.getByRole("link", { name: /general environments/ })).toHaveAttribute("href", "/benchmarks");
  });
});
