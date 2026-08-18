import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";

import type { AtifTrajectory, RealTrialRecord } from "@/contracts";
import { deriveRun } from "@/lib/atif";
import claudeCodeSample from "@/data/real/sample-claude-code.json";
import codexSample from "@/data/real/sample-codex.json";

import type { ModuleCapabilities } from "../types";
import TrajectoryViewer from "./module";
import { trajectoryViewerConfigSchema, type TrajectoryViewerConfig } from "./manifest";

/**
 * The viewer's OWN state, which is the filter set and nothing else.
 *
 * Derivation is tested in `lib/atif.test.ts` against the same real
 * trajectories; asserting it again through the DOM would prove less and break
 * on styling. What only a render can show is that the controls are wired to
 * the filter, that a control with nothing to filter is not offered, and that
 * a value the agent never reported is drawn as a dash rather than a zero.
 */

const CODEX = (codexSample as unknown as RealTrialRecord).trajectory;
const CLAUDE = (claudeCodeSample as unknown as RealTrialRecord).trajectory;

const CAPS: ModuleCapabilities = { canWrite: false, canReview: false, isAdmin: false };

function renderViewer(
  trajectory: AtifTrajectory,
  overrides: Partial<TrajectoryViewerConfig> = {},
) {
  return render(
    <TrajectoryViewer
      instanceId="tv"
      config={trajectoryViewerConfigSchema.parse(overrides) as TrajectoryViewerConfig}
      data={{ trajectory }}
      actions={{}}
      capabilities={CAPS}
    />,
  );
}

/** "showing N / M" — the viewer's single source of truth for what is visible. */
function visibleCount(): { shown: number; total: number } {
  const text = screen.getByText(/^\d+ \/ \d+$/).textContent as string;
  const [shown, total] = text.split("/").map((n) => Number(n.trim()));
  return { shown, total };
}

describe("header", () => {
  it("renders the agent, model and schema version from the trajectory", () => {
    renderViewer(CODEX);
    expect(screen.getByText("codex")).toBeInTheDocument();
    expect(screen.getByText("gpt-5.4-mini")).toBeInTheDocument();
    expect(screen.getByText("ATIF-v1.7")).toBeInTheDocument();
  });

  it("is complete when final_metrics is present and streaming when it is not", () => {
    const { unmount } = renderViewer(CODEX);
    expect(screen.getByText("complete")).toBeInTheDocument();
    unmount();

    renderViewer({ ...CODEX, final_metrics: null });
    expect(screen.getByText("streaming")).toBeInTheDocument();
  });

  it("shows the cost meter, and hides it when configured off", () => {
    const { unmount } = renderViewer(CODEX);
    expect(screen.getByText("cost")).toBeInTheDocument();
    unmount();

    renderViewer(CODEX, { showCost: false });
    expect(screen.queryByText("cost")).not.toBeInTheDocument();
  });
});

describe("source filtering", () => {
  it("hides scene-setting steps by default, per SPEC §8.4i", () => {
    // The real codex preamble is a 6 KB skills manifest. Leading with it
    // would make the first thing a reader sees the least interesting thing.
    renderViewer(CODEX);
    const run = deriveRun(CODEX);
    const agentSteps = run.steps.filter((s) => s.source === "agent").length;

    expect(visibleCount()).toEqual({ shown: agentSteps, total: run.steps.length });
    expect(agentSteps).toBeLessThan(run.steps.length);
  });

  it("shows every source when showScene is on", () => {
    renderViewer(CODEX, { showScene: true });
    const total = deriveRun(CODEX).steps.length;
    expect(visibleCount()).toEqual({ shown: total, total });
  });

  it("adds a source back when its toggle is pressed", async () => {
    const user = userEvent.setup();
    renderViewer(CODEX);
    const before = visibleCount().shown;

    await user.click(screen.getByRole("button", { name: "system" }));
    expect(visibleCount().shown).toBeGreaterThan(before);
  });

  it("does not offer a source the trajectory has none of", () => {
    // claude-code emits no `system` steps at all, and a dead toggle is worse
    // than an absent one.
    expect(deriveRun(CLAUDE).steps.some((s) => s.source === "system")).toBe(false);

    renderViewer(CLAUDE, { showScene: true });
    expect(screen.queryByRole("button", { name: "system" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "agent" })).toBeInTheDocument();
  });
});

describe("search and tool filters", () => {
  it("narrows to steps matching the query and restores on clear", async () => {
    const user = userEvent.setup();
    renderViewer(CODEX);
    const before = visibleCount().shown;

    const search = screen.getByRole("searchbox", { name: /search trajectory/i });
    await user.type(search, "zzz-definitely-not-present-zzz");
    expect(visibleCount().shown).toBe(0);
    expect(screen.getByText(/No step matches/)).toBeInTheDocument();

    await user.clear(search);
    expect(visibleCount().shown).toBe(before);
  });

  it("filters to one tool, listing each tool with its call count", async () => {
    const user = userEvent.setup();
    renderViewer(CODEX);
    const run = deriveRun(CODEX);
    const tool = run.tools[0];

    const select = screen.getByRole("combobox", { name: /filter by tool/i });
    expect(within(select).getByText(`${tool.name} (${tool.calls})`)).toBeInTheDocument();

    await user.selectOptions(select, tool.name);
    const expected = run.steps.filter(
      (s) => s.source === "agent" && s.toolCalls.some((c) => c.name === tool.name),
    ).length;
    expect(visibleCount().shown).toBe(expected);
  });

  it("offers a failures filter only when there are failing results", async () => {
    const user = userEvent.setup();
    const run = deriveRun(CODEX);
    expect(run.shape.failureSteps.length).toBeGreaterThan(0);

    renderViewer(CODEX);
    const toggle = screen.getByRole("button", { name: `failures ${run.shape.failureSteps.length}` });
    await user.click(toggle);
    expect(visibleCount().shown).toBe(run.shape.failureSteps.length);
  });

  it("combines the source and failure filters conjunctively", async () => {
    const user = userEvent.setup();
    const run = deriveRun(CODEX);

    renderViewer(CODEX, { showScene: true });
    await user.click(
      screen.getByRole("button", { name: `failures ${run.shape.failureSteps.length}` }),
    );
    expect(visibleCount().shown).toBe(run.shape.failureSteps.length);
  });
});

describe("the run-shape strip", () => {
  it("draws one cell per step, whatever the filters hide", () => {
    renderViewer(CODEX);
    const strip = screen.getByRole("list", { name: /run shape/i });
    // The strip is the whole run's profile. Filtering it too would defeat it:
    // you cannot see where a run went wrong by looking only at the parts you
    // already selected.
    expect(within(strip).getAllByRole("listitem")).toHaveLength(deriveRun(CODEX).steps.length);
  });

  it("labels each cell with what happened there", () => {
    renderViewer(CODEX);
    const strip = screen.getByRole("list", { name: /run shape/i });
    expect(within(strip).getByLabelText(/^step 1 · system/)).toBeInTheDocument();
  });

  it("can be turned off", () => {
    renderViewer(CODEX, { showMinimap: false });
    expect(screen.queryByRole("list", { name: /run shape/i })).not.toBeInTheDocument();
  });
});

describe("per-step cost", () => {
  it("prints nothing per step for an agent that reports no per-step cost", () => {
    // claude-code reports cost only in `final_metrics`. Rendering 0.0000 on
    // every row would be inventing a number the agent never produced.
    const run = deriveRun(CLAUDE);
    expect(run.summary.costKnownPerStep).toBe(false);

    renderViewer(CLAUDE);
    expect(screen.queryByText("$0.0000")).not.toBeInTheDocument();
    // The run total is still shown.
    expect(screen.getByText("cost")).toBeInTheDocument();
  });
});

describe("empty and degenerate trajectories", () => {
  it("says a run has not started rather than rendering an empty list", () => {
    renderViewer({ ...CODEX, steps: [], final_metrics: null });
    expect(screen.getByText(/No steps yet/)).toBeInTheDocument();
  });

  it("renders a trajectory with no tool calls at all", () => {
    renderViewer({
      ...CODEX,
      steps: [{ step_id: 1, source: "agent", message: "just prose" }],
    });
    expect(screen.getByText("just prose")).toBeInTheDocument();
    expect(visibleCount()).toEqual({ shown: 1, total: 1 });
  });
});
