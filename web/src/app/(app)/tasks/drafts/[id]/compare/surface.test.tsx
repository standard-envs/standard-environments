import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import type { HarborChecksSubject } from "@/data/harbor-checks";
import type { ModuleHostProps } from "@/modules/host";

import { ForkComparisonSurface } from "./surface";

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
    resources: { forkComparison: { revisionId: "revision-1" } },
    actions: {},
  }),
}));

vi.mock("@/components/harbor-checks", () => ({
  HarborChecks: ({ subject, canWrite }: { subject: HarborChecksSubject; canWrite: boolean }) => (
    <p data-testid="harbor-checks">
      {JSON.stringify(subject)} {String(canWrite)}
    </p>
  ),
}));

vi.mock("@/modules/host", () => ({
  ModuleHost: ({ actions }: ModuleHostProps) => (
    <button type="button" onClick={() => actions["ui.openDraft"]?.("draft-1")}>
      Exercise wired editor
    </button>
  ),
}));

describe("ForkComparisonSurface", () => {
  it("runs Harbor checks on the fork's current revision and keeps the editor route", async () => {
    const user = userEvent.setup();
    render(<ForkComparisonSurface draftId="draft-1" />);

    expect(screen.getByTestId("harbor-checks")).toHaveTextContent(
      '{"kind":"draft","id":"draft-1","revisionId":"revision-1"} true',
    );
    await user.click(screen.getByRole("button", { name: "Exercise wired editor" }));
    expect(routerPush).toHaveBeenCalledWith("/tasks/drafts/draft-1");
  });
});
