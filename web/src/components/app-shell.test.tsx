import { render, screen } from "@testing-library/react";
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

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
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
