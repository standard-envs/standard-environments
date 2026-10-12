import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { ComparisonGateRunError } from "@/contracts";

import { ModuleInstance } from "../host";
import type {
  ActionEnvelope,
  ModuleCapabilities,
  ResourceEnvelope,
} from "../types";

const capabilities: ModuleCapabilities = {
  canWrite: true,
  canReview: false,
  isAdmin: false,
  isOwner: false,
};

const comparison = {
  draftId: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
  gateRun: { revisionId: "revision-1", estimatedUsd: 0.5, active: false },
  parent: {
    label: "acme/proven-widget",
    digest: `sha256:${"a".repeat(64)}`,
    bundle: {
      instruction: "Reconcile every account.",
      criteria: { aggregation: "weighted_mean", criteria: [] },
      taskToml: 'name = "acme/proven-widget"',
      apps: ["sheets", "clock"],
    },
    instruments: {
      gate: { status: "measured", summary: "passing · nop 0.00 · oracle 1.00" },
      criterionResults: { status: "not_measured" },
      hintCurve: { status: "measured", summary: "1 run · 2 models · 2 members · 3 trials" },
      failureAttribution: {
        status: "measured",
        summary: "1 run · 2 models · 2 members · 2 trials · task: missing affordance ×1",
      },
    },
  },
  fork: {
    label: "acme/learned-widget",
    digest: `sha256:${"b".repeat(64)}`,
    bundle: {
      instruction: "Reconcile every account and explain discrepancies.",
      criteria: { aggregation: "all_pass", criteria: [] },
      taskToml: 'name = "acme/learned-widget"',
      apps: ["clock", "docs"],
    },
    instruments: {
      gate: { status: "not_measured" },
      criterionResults: { status: "not_measured" },
      hintCurve: { status: "not_measured" },
      failureAttribution: { status: "not_measured" },
    },
  },
  diff: {
    instruction: {
      status: "changed",
      lines: [
        { kind: "removed", value: "Reconcile every account." },
        {
          kind: "added",
          value: "Reconcile every account and explain discrepancies.",
        },
      ],
    },
    criteria: {
      status: "changed",
      changes: [
        {
          id: "ledger-balanced",
          status: "changed",
          fields: [
            {
              field: "statement",
              parent: "Ledger is balanced",
              fork: "Ledger is balanced with evidence",
            },
            { field: "weight", parent: "2", fork: "1" },
          ],
        },
        { id: "legacy-check", status: "removed", fields: [] },
        { id: "explanation", status: "added", fields: [] },
      ],
    },
    taskToml: {
      status: "unchanged",
      lines: [],
      identityChange: {
        parent: "acme/proven-widget",
        fork: "acme/learned-widget",
      },
    },
    apps: { status: "changed", added: ["docs"], removed: ["sheets"] },
  },
};

function renderComparison(
  value: unknown = comparison,
  actions: ActionEnvelope = {},
) {
  return render(
    <ModuleInstance
      instance={{ instanceId: "fork-diff", moduleId: "fork-comparison", config: {} }}
      resources={{ forkComparison: value } as unknown as ResourceEnvelope}
      actions={actions}
      capabilities={capabilities}
    />,
  );
}

describe("fork comparison module", () => {
  it("renders compact field deltas instead of two raw bundle copies", async () => {
    renderComparison();

    expect(
      await screen.findByRole("heading", { name: "Parent vs fork comparison" }),
    ).toBeInTheDocument();
    const changes = screen.getByRole("region", { name: "Bundle changes" });
    for (const field of ["Instruction", "Criteria", "task.toml", "Apps"]) {
      expect(within(changes).getByRole("heading", { name: field })).toBeInTheDocument();
    }
    expect(within(changes).getByText("− Reconcile every account.")).toBeVisible();
    expect(
      within(changes).getByText(
        "+ Reconcile every account and explain discrepancies.",
      ),
    ).toBeVisible();
    expect(within(changes).getByText("ledger-balanced")).toBeVisible();
    expect(within(changes).getByText(/statement.*Ledger is balanced.*Ledger is balanced with evidence/)).toBeVisible();
    expect(within(changes).getByText("weight 2 → 1")).toBeVisible();
    expect(within(changes).getByText("legacy-check removed")).toBeVisible();
    expect(within(changes).getByText("explanation added")).toBeVisible();
    expect(within(changes).getByText("+ docs")).toBeVisible();
    expect(within(changes).getByText("− sheets")).toBeVisible();
    expect(
      within(changes).getByText(
        "Task identity acme/proven-widget → acme/learned-widget",
      ),
    ).toBeVisible();
    expect(within(changes).getByText("Content unchanged")).toBeVisible();

    const parent = screen.getByRole("region", { name: "Parent acme/proven-widget" });
    const fork = screen.getByRole("region", { name: "Fork acme/learned-widget" });
    expect(within(parent).queryByText("Reconcile every account.")).not.toBeInTheDocument();
    expect(
      within(fork).queryByText("Reconcile every account and explain discrepancies."),
    ).not.toBeInTheDocument();
  });

  it("collapses unchanged fields without rendering their raw content", async () => {
    renderComparison({
      ...comparison,
      diff: {
        instruction: { status: "unchanged", lines: [] },
        criteria: { status: "unchanged", changes: [] },
        taskToml: { status: "unchanged", lines: [] },
        apps: { status: "unchanged", added: [], removed: [] },
      },
    });

    const changes = await screen.findByRole("region", { name: "Bundle changes" });
    expect(within(changes).getByText("Instruction unchanged")).toBeVisible();
    expect(within(changes).getByText("Criteria unchanged")).toBeVisible();
    expect(within(changes).getByText("Content unchanged")).toBeVisible();
    expect(within(changes).getByText("Apps unchanged")).toBeVisible();
    expect(within(changes).queryByText("Reconcile every account.")).not.toBeInTheDocument();
  });

  it("uses real headings and definition lists for each diagnostic region", async () => {
    renderComparison();

    const parent = await screen.findByRole("region", {
      name: "Parent acme/proven-widget",
    });
    const fork = screen.getByRole("region", { name: "Fork acme/learned-widget" });
    expect(
      within(parent).getByRole("heading", { name: "Parent acme/proven-widget" }),
    ).toBeVisible();
    expect(
      within(fork).getByRole("heading", { name: "Fork acme/learned-widget" }),
    ).toBeVisible();
    for (const region of [parent, fork]) {
      expect(region.querySelectorAll("dl > div > dt")).toHaveLength(4);
      expect(region.querySelectorAll("dl > div > dd")).toHaveLength(4);
      for (const term of [
        "Gate",
        "Criterion outcomes",
        "Hint curve",
        "Failure attribution",
      ]) {
        expect(within(region).getByText(term, { selector: "dt" })).toBeVisible();
      }
    }
    expect(within(fork).getAllByText("not measured")).toHaveLength(4);
    expect(within(fork).queryByText(/oracle 1\.00/)).not.toBeInTheDocument();
  });

  it("requires explicit confirmation of the server preflight before running the fork gate", async () => {
    const runGate = vi.fn().mockResolvedValue(undefined);
    const user = userEvent.setup();
    renderComparison(comparison, { "draft.runGate": runGate });

    await user.click(await screen.findByRole("button", { name: "Run fork gate" }));
    expect(runGate).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Confirm spend $0.50" }));
    expect(runGate).toHaveBeenCalledOnce();
  });

  it("keeps typed gate refusals and their remedy adjacent to the run control", async () => {
    const refusal = new ComparisonGateRunError(
      "Credential selection is ambiguous.",
      "credential_conflict",
      "Review saved credentials in Settings, then retry.",
    );
    const runGate = vi.fn().mockRejectedValue(refusal);
    const user = userEvent.setup();
    renderComparison(comparison, { "draft.runGate": runGate });

    await user.click(await screen.findByRole("button", { name: "Run fork gate" }));
    await user.click(screen.getByRole("button", { name: "Confirm spend $0.50" }));

    const controls = screen.getByRole("group", { name: "Fork gate controls" });
    expect(await within(controls).findByRole("alert")).toHaveTextContent(
      "Credential selection is ambiguous.",
    );
    expect(within(controls).getByText(/Review saved credentials/)).toBeVisible();
    expect(screen.getByRole("region", { name: "Bundle changes" })).toBeVisible();
  });

  it("keeps editing separate from the opt-in comparison", async () => {
    const openDraft = vi.fn();
    renderComparison(comparison, { "ui.openDraft": openDraft });

    await userEvent.click(await screen.findByRole("button", { name: "Edit fork" }));
    expect(openDraft).toHaveBeenCalledWith(comparison.draftId);
  });
});


it("shows rubric source edits when projected criteria are unchanged", async () => {
  renderComparison({
    ...comparison,
    diff: { ...comparison.diff, criteria: { status: "changed", changes: [], documents: [{
      path: "tests/grading_config.json", status: "changed", diff: { status: "changed", lines: [
        { kind: "removed", value: "Old scoring policy" },
        { kind: "added", value: "New scoring policy" },
      ] },
    }] } },
  });
  const changes = await screen.findByRole("region", { name: "Bundle changes" });
  expect(within(changes).getByText("tests/grading_config.json")).toBeVisible();
  expect(within(changes).getByText("+ New scoring policy")).toBeVisible();
  expect(within(changes).queryByText("Criteria unchanged")).not.toBeInTheDocument();
});


it.each(["added", "removed"] as const)("labels an empty %s rubric document", async (status) => {
  renderComparison({ ...comparison, diff: { ...comparison.diff, criteria: {
    status: "changed", changes: [], documents: [{ path: "tests/empty.md", status, diff: { status: "changed", lines: [] } }],
  } } });
  const changes = await screen.findByRole("region", { name: "Bundle changes" });
  expect(within(changes).getByText(`tests/empty.md ${status}`)).toBeVisible();
  expect(within(changes).queryByText("Rubric unchanged")).not.toBeInTheDocument();
});
