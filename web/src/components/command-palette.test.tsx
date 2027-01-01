import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as identityStore from "@/lib/identity-store";

import { CommandPalette, openCommandPalette } from "./command-palette";

const routerPush = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
}));

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  routerPush.mockReset();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("CommandPalette", () => {
  it("indexes Workspace sections, Explore routes, and Settings without retired Hub", async () => {
    const user = userEvent.setup();
    render(<CommandPalette />);
    openCommandPalette();

    const dialog = await screen.findByRole("dialog", { name: "Command palette" });
    expect(within(dialog).getByText("Go to My benchmarks")).toBeVisible();
    expect(within(dialog).getByText("Go to Tasks")).toBeVisible();
    expect(within(dialog).getByText("Go to Evals")).toBeVisible();
    expect(within(dialog).getByText("Go to Eval library")).toBeVisible();
    expect(within(dialog).getByText("Go to Eval planner")).toBeVisible();
    expect(within(dialog).getByText("Go to Workflows")).toBeVisible();
    expect(within(dialog).getByText("Go to Refinements")).toBeVisible();
    expect(within(dialog).getByText("Go to Benchmarks")).toBeVisible();
    expect(within(dialog).getByText("Go to Harnesses")).toBeVisible();
    expect(within(dialog).getByText("Go to MCP")).toBeVisible();
    expect(within(dialog).getByText("Go to Campaigns")).toBeVisible();
    expect(within(dialog).getByText("Go to Settings")).toBeVisible();
    expect(within(dialog).queryByText("Go to Hub")).toBeNull();

    await user.click(within(dialog).getByText("Go to Workflows"));
    expect(routerPush).toHaveBeenCalledWith("/tasks?section=workflows");
  });

  it("indexes deployment section children and respects audience visibility", async () => {
    vi.resetModules();
    vi.doMock("@/app/(app)/tasks/tasks-extensions", () => ({
      EXTRA_TASKS_SECTIONS: [
        {
          id: "sandboxes",
          label: "Agent Control Plane",
          audience: "owner",
          children: [
            { id: "sandboxes", label: "Sandboxes", href: "/tasks?section=sandboxes" },
            { id: "mcp", label: "MCP Connections", tab: "mcp", href: "/tasks?section=sandboxes&tab=mcp" },
          ],
        },
      ],
    }));
    try {
      const { CommandPalette: MockedPalette, openCommandPalette: openPalette } = await import("./command-palette");
      const { IdentityProvider: MockedIdentityProvider } = await import("@/lib/identity");
      const user = userEvent.setup();

      const view = render(
        <MockedIdentityProvider initialIdentity={identityStore.PRESETS.contributor}>
          <MockedPalette />
        </MockedIdentityProvider>,
      );
      openPalette();
      const contributorDialog = await screen.findByRole("dialog", { name: "Command palette" });
      expect(within(contributorDialog).queryByText("Go to Agent Control Plane: MCP Connections")).toBeNull();
      view.unmount();

      render(
        <MockedIdentityProvider initialIdentity={identityStore.PRESETS.admin}>
          <MockedPalette />
        </MockedIdentityProvider>,
      );
      openPalette();
      const ownerDialog = await screen.findByRole("dialog", { name: "Command palette" });
      await user.click(within(ownerDialog).getByText("Go to Agent Control Plane: MCP Connections"));
      expect(routerPush).toHaveBeenCalledWith("/tasks?section=sandboxes&tab=mcp");
    } finally {
      vi.doUnmock("@/app/(app)/tasks/tasks-extensions");
      vi.resetModules();
    }
  });
});
