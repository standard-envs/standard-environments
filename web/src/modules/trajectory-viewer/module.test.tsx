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

const CAPS: ModuleCapabilities = { canWrite: false, canReview: false, isAdmin: false, isOwner: false };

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

/* ─────────────────────────────────────────────────────────────────────────
   Regressions found by independent review
   ───────────────────────────────────────────────────────────────────────── */

describe("the source filter means one thing on every click", () => {
  it("starts with only the sources it will actually show pressed", () => {
    // It used to start empty and lean on filterSteps reading empty as "all",
    // so every chip rendered pressed while only agent steps were listed.
    renderViewer(CODEX);
    expect(screen.getByRole("button", { name: "agent" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "system" })).toHaveAttribute("aria-pressed", "false");
  });

  it("presses every chip when scene steps are shown", () => {
    renderViewer(CODEX, { showScene: true });
    for (const source of ["agent", "user", "system"]) {
      expect(screen.getByRole("button", { name: source })).toHaveAttribute("aria-pressed", "true");
    }
  });

  it("clicking a lit chip hides THAT source, not the others", async () => {
    // The inverted behaviour: with all chips lit, clicking `agent` set
    // sources to ["agent"] and hid user/system — the opposite of the click.
    const user = userEvent.setup();
    renderViewer(CODEX, { showScene: true });
    const total = deriveRun(CODEX).steps.length;
    const agentSteps = deriveRun(CODEX).steps.filter((s) => s.source === "agent").length;

    expect(visibleCount()).toEqual({ shown: total, total });
    await user.click(screen.getByRole("button", { name: "agent" }));

    expect(screen.getByRole("button", { name: "agent" })).toHaveAttribute("aria-pressed", "false");
    expect(visibleCount().shown).toBe(total - agentSteps);
  });

  it("shows nothing when every source is switched off", async () => {
    const user = userEvent.setup();
    renderViewer(CODEX, { showScene: true });
    for (const source of ["agent", "user", "system"]) {
      await user.click(screen.getByRole("button", { name: source }));
    }
    expect(visibleCount().shown).toBe(0);
    expect(screen.getByText(/No step matches/)).toBeInTheDocument();
  });

  it("round-trips: switching a source off and on restores the count", async () => {
    const user = userEvent.setup();
    renderViewer(CODEX, { showScene: true });
    const before = visibleCount().shown;
    await user.click(screen.getByRole("button", { name: "system" }));
    expect(visibleCount().shown).toBeLessThan(before);
    await user.click(screen.getByRole("button", { name: "system" }));
    expect(visibleCount().shown).toBe(before);
  });
});

describe("the stall label reports the pause it measured", () => {
  const at = (s: number) => new Date(Date.UTC(2026, 7, 17, 12, 0, s)).toISOString();

  it("names the gap BEFORE the step, not the one after it", () => {
    renderViewer({
      ...CODEX,
      steps: [
        { step_id: 1, source: "agent", timestamp: at(0), message: "one" },
        { step_id: 2, source: "agent", timestamp: at(1), message: "two" },
        { step_id: 3, source: "agent", timestamp: at(2), message: "three" },
        { step_id: 4, source: "agent", timestamp: at(92), message: "after the stall" },
        { step_id: 5, source: "agent", timestamp: at(93), message: "five" },
      ],
    });
    // 90s of silence preceded step 4; 1s followed it. The label read "1s".
    expect(screen.getByText(/stalled 1:30 before this/)).toBeInTheDocument();
    expect(screen.queryByText(/stalled 1.0s/)).not.toBeInTheDocument();
  });

  it("labels a stall on the final step, which has no duration at all", () => {
    renderViewer({
      ...CODEX,
      steps: [
        { step_id: 1, source: "agent", timestamp: at(0), message: "one" },
        { step_id: 2, source: "agent", timestamp: at(1), message: "two" },
        { step_id: 3, source: "agent", timestamp: at(2), message: "three" },
        { step_id: 4, source: "agent", timestamp: at(92), message: "last" },
      ],
    });
    expect(screen.getByText(/stalled 1:30 before this/)).toBeInTheDocument();
  });
});

describe("credentials never reach the screen", () => {
  const SECRET = `sk-ant-api03-${"Q".repeat(40)}`;

  it("redacts a token out of a message, an argument, and a result", () => {
    const { container } = renderViewer({
      ...CODEX,
      steps: [
        {
          step_id: 1,
          source: "agent",
          message: `using ${SECRET}`,
          tool_calls: [
            { tool_call_id: "c1", function_name: "curl", arguments: { header: `Bearer ${SECRET}` } },
          ],
          observation: { results: [{ source_call_id: "c1", content: `echoed ${SECRET}` }] },
        },
      ],
    });
    expect(container.textContent).not.toContain(SECRET);
    expect(screen.getAllByText(/«redacted:anthropic-api-key»/).length).toBeGreaterThan(0);
  });

  it("badges the step so the leak is visible, not silent", () => {
    renderViewer({
      ...CODEX,
      steps: [{ step_id: 1, source: "agent", message: `token ${SECRET}` }],
    });
    expect(screen.getByText("credential in artifact")).toBeInTheDocument();
  });

  it("does not claim the stored artifact was scrubbed, because it was not", () => {
    // Redaction here is render-time only — `scripts/extract-trials.mjs` writes
    // the trajectory verbatim and the served JSON still carries the token. A
    // badge reading "credential redacted" would tell a reader the artifact is
    // clean, which is the opposite of the actionable fact.
    renderViewer({
      ...CODEX,
      steps: [{ step_id: 1, source: "agent", message: `token ${SECRET}` }],
    });
    const badge = screen.getByText("credential in artifact");
    expect(badge).toHaveAttribute("title", expect.stringContaining("masked in this view only"));
    expect(badge).toHaveAttribute("title", expect.stringContaining("artifact on disk is unchanged"));
    expect(screen.queryByText("credential redacted")).not.toBeInTheDocument();
  });

  it("leaves a clean real trajectory unbadged", () => {
    renderViewer(CODEX);
    expect(screen.queryByText("credential in artifact")).not.toBeInTheDocument();
  });
});

describe("malformed and truncated trajectories degrade rather than crash", () => {
  it("renders a step whose observation is an unrecognised shape", () => {
    renderViewer({
      ...CODEX,
      steps: [
        {
          step_id: 1,
          source: "agent",
          message: "probe",
          tool_calls: [{ tool_call_id: "c1", function_name: "ls", arguments: {} }],
          observation: "[1,2,3]" as never,
        },
      ],
    });
    // Preserved as text AND attributed to the single call that produced it,
    // rather than shown as a loose payload under "no result recorded".
    expect(screen.getByText("[1,2,3]")).toBeInTheDocument();
    expect(screen.queryByText("no result recorded")).not.toBeInTheDocument();
  });

  it("renders a truncated JSON observation as the text it is", () => {
    const truncated = '{"results": [{"source_call_id": "c1", "content": "half a resu';
    renderViewer({
      ...CODEX,
      steps: [
        {
          step_id: 1,
          source: "agent",
          message: "probe",
          tool_calls: [{ tool_call_id: "c1", function_name: "ls", arguments: {} }],
          observation: truncated as never,
        },
      ],
    });
    expect(screen.getByText(truncated)).toBeInTheDocument();
  });

  it("survives steps missing every optional field", () => {
    renderViewer({ ...CODEX, steps: [{ step_id: 1, source: "agent" }] });
    expect(visibleCount()).toEqual({ shown: 1, total: 1 });
  });

  it("survives a trajectory with no final_metrics and no timestamps", () => {
    renderViewer({
      ...CODEX,
      final_metrics: null,
      steps: [
        { step_id: 2, source: "agent", message: "out of order" },
        { step_id: 1, source: "agent", message: "first" },
      ],
    });
    expect(screen.getByText("streaming")).toBeInTheDocument();
    expect(visibleCount()).toEqual({ shown: 2, total: 2 });
  });
});

describe("a step message keeps its line spacing", () => {
  /** The merged classes on the paragraph showing *text*; jsdom has no Tailwind CSS, so these are the spacing it gets. */
  const classes = (text: string) => screen.getByText(text).className.split(" ");

  it("keeps relaxed leading under a scene step's smaller monospace size, clamped and open", async () => {
    const user = userEvent.setup();
    renderViewer({
      ...CODEX,
      steps: [
        { step_id: 1, source: "system", message: "scene text" },
        { step_id: 2, source: "agent", message: "agent text" },
      ],
    }, { showScene: true });

    expect(classes("agent text")).toEqual(expect.arrayContaining(["text-[12.5px]", "leading-relaxed"]));
    expect(classes("agent text")).not.toContain("font-mono");
    expect(classes("scene text")).toEqual(expect.arrayContaining(["font-mono", "text-[11.5px]", "leading-relaxed", "line-clamp-2"]));
    expect(classes("scene text")).not.toContain("text-[12.5px]");

    await user.click(screen.getByRole("button", { name: "system ▸", expanded: false }));
    expect(classes("scene text")).toEqual(expect.arrayContaining(["font-mono", "text-[11.5px]", "leading-relaxed"]));
    expect(classes("scene text")).not.toContain("line-clamp-2");
  });
});

/** One agent step calling `read` with *args*, the shape the converter writes. */
function calling(args: Record<string, unknown>): AtifTrajectory {
  return {
    ...CODEX,
    steps: [
      {
        step_id: 1,
        source: "agent",
        tool_calls: [{ tool_call_id: "c1", function_name: "read", arguments: args }],
      },
    ],
  };
}

describe("a tool call's input is never cut without the rest", () => {
  const PATH = "/work/repo/services/api/src/ge_api/services/trace_reads.py";

  it.each([
    ["a string over 42 characters", { path: PATH }, PATH],
    ["an object", { options: { a: 1 } }, '"a": 1'],
    ["a list", { files: ["a.ts", "b.ts"] }, '"b.ts"'],
    ["a line over 110 characters", { a: "x".repeat(40), b: "y".repeat(40), c: "z".repeat(40) }, "z".repeat(40)],
  ])("shows the whole input for %s", (_, args, whole) => {
    renderViewer(calling(args));
    expect(document.querySelector("pre")?.textContent).toContain(whole);
  });

  it("keeps two short strings on one line", () => {
    renderViewer(calling({ path: "a.ts", mode: "r" }));
    expect(screen.getByText('path="a.ts" mode="r"')).toBeInTheDocument();
    expect(document.querySelector("pre")).toBeNull();
  });

  it("wraps the one-line input in a narrow window instead of cutting it off", () => {
    renderViewer(calling({ path: "a.ts", mode: "r" }));
    const line = screen.getByText('path="a.ts" mode="r"');
    expect(line).toHaveClass("break-all");
    expect(line).not.toHaveClass("truncate");
  });
});

describe("a step's thinking", () => {
  const THOUGHT: AtifTrajectory = {
    ...CODEX,
    steps: [
      { step_id: 1, source: "agent", message: "reading", reasoning_content: "weigh the ledger first" },
      { step_id: 2, source: "agent", message: "done" },
    ],
  };

  it("is a closed row marked as thinking that opens to the text", async () => {
    renderViewer(THOUGHT);
    const row = screen.getByRole("button", { name: /thinking/ });
    expect(row).toHaveAttribute("aria-expanded", "false");
    expect(row).toHaveTextContent("thinking· 22 chars");
    expect(screen.getByLabelText("thinking")).toBeInTheDocument();
    expect(screen.queryByText("weigh the ledger first")).not.toBeInTheDocument();
    expect(row).not.toHaveAttribute("aria-controls");
    await userEvent.click(row);
    expect(document.getElementById(row.getAttribute("aria-controls")!)).toHaveTextContent("weigh the ledger first");
  });

  it("never loads an image the trace text points at", async () => {
    renderViewer({
      ...CODEX,
      steps: [{ step_id: 1, source: "agent", reasoning_content: "![shot](https://example.test/p.png)" }],
    });
    await userEvent.click(screen.getByRole("button", { name: /thinking/ }));
    expect(screen.getByText("[image: shot]")).toBeInTheDocument();
    expect(document.querySelector("img[src]")).toBeNull();
  });

  it("is found by the page's search and stays closed", async () => {
    renderViewer(THOUGHT);
    await userEvent.type(screen.getByRole("searchbox", { name: "Search trajectory" }), "ledger");
    expect(visibleCount()).toEqual({ shown: 1, total: 2 });
    expect(screen.queryByText("weigh the ledger first")).not.toBeInTheDocument();
  });
});
