import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import type { ModuleHostProps } from "@/modules/host";

import { ForkComparisonSurface } from "./surface";

const runGate = vi.hoisted(() => vi.fn());
const routerPush = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
}));

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({
    identity: { userId: "dev-contributor" },
    capabilities: { canWrite: true, canReview: false, isAdmin: false },
  }),
}));

vi.mock("@/data/hooks", () => ({
  useForkComparison: () => ({
    isLoading: false,
    error: null,
    resources: { forkComparison: {} },
    actions: { "draft.runGate": runGate },
  }),
}));

vi.mock("@/modules/host", () => ({
  ModuleHost: ({ actions }: ModuleHostProps) => (
    <div>
      <button type="button" onClick={() => void actions["draft.runGate"]?.()}>
        Exercise wired gate
      </button>
      <button type="button" onClick={() => actions["ui.openDraft"]?.("draft-1")}>
        Exercise wired editor
      </button>
    </div>
  ),
}));

describe("ForkComparisonSurface", () => {
  it("supplies the production gate action and coherent draft route intent", async () => {
    const user = userEvent.setup();
    render(<ForkComparisonSurface draftId="draft-1" />);

    await user.click(screen.getByRole("button", { name: "Exercise wired gate" }));
    expect(runGate).toHaveBeenCalledOnce();

    await user.click(screen.getByRole("button", { name: "Exercise wired editor" }));
    expect(routerPush).toHaveBeenCalledWith("/tasks/drafts/draft-1");
  });
});
