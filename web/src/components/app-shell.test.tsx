import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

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
    render(<AppShell><p>workspace</p></AppShell>);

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
});
