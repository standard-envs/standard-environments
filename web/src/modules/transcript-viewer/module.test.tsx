import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useLayoutEffect, type ReactNode } from "react";
import { renderToString } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { Transcript, TranscriptStep } from "@/contracts";
import * as fixtures from "@/data/fixtures";
import { boxLayout, sizeWatcher } from "@/lib/follow-end.test-support";
import { retainedMetricsSchema } from "@/lib/retained-metrics";

import type { ModuleCapabilities } from "../types";
import TranscriptViewer from "./module";
import { transcriptViewerConfigSchema } from "./manifest";
import type { TranscriptViewerConfig } from "./manifest";
import { outlineTrajectory, segmentTimeline } from "./trajectory-turns";

/**
 * The transcript viewer's own state.
 *
 * Worth saying plainly, because the ticket asked for "the trajectory viewer's
 * streaming state": there is no streaming here. The module takes a whole
 * `Transcript` as a prop and derives everything from it; its only local state
 * is per-step payload expansion. What is testable, and what these tests cover,
 * is the derived state -- which steps survive the config filter, what the
 * status indicator does across the four `TrialStatus` values, and the expand
 * toggle. See the ticket's Review section.
 */

const CAPS: ModuleCapabilities = { canWrite: true, canReview: true, isAdmin: true, isOwner: true };

afterEach(() => vi.restoreAllMocks());

function config(overrides: Partial<TranscriptViewerConfig> = {}): TranscriptViewerConfig {
  return transcriptViewerConfigSchema.parse(overrides);
}

function renderViewer(
  transcript: Transcript,
  overrides: Partial<TranscriptViewerConfig> = {},
) {
  return render(
    <TranscriptViewer
      instanceId="tv"
      config={config(overrides)}
      data={{ transcript }}
      actions={{}}
      capabilities={CAPS}
    />,
  );
}

const step = (over: Partial<TranscriptStep> & Pick<TranscriptStep, "id" | "kind">) => ({
  name: `${over.kind} step`,
  detail: "detail",
  durationMs: 100,
  ...over,
});

function transcriptWith(
  steps: readonly TranscriptStep[],
  over: Partial<Transcript> = {},
): Transcript {
  return { ...fixtures.transcript, steps, ...over };
}

describe("header", () => {
  /** Missing siblings and missing counters both preserve known input and output evidence. */
  it.each([true, false])("shows both token subtotals with missing inventory=%s", (missingInventory) => {
    const covered = missingInventory ? 2 : 1;
    renderViewer(transcriptWith([], {
      tokens: { input: null, cache: 19_200, output: null },
      retainedMetrics: retainedMetricsSchema.parse({
        total_trajectories: 2,
        observed_trajectories: 2,
        missing_trajectory_inventory: missingInventory,
        known_prompt_tokens: 1_234,
        prompt_tokens_covered_trajectories: covered,
        known_completion_tokens: 56,
        completion_tokens_covered_trajectories: covered,
      }),
    }));

    expect(screen.getByText("1,234 · partial input")).toBeInTheDocument();
    expect(screen.getByText("56 · partial output")).toBeInTheDocument();
    expect(screen.getByText("19,200 cache")).toBeInTheDocument();
  });

  it("shows model, token, cost, and measurement provenance", () => {
    renderViewer(fixtures.transcript);
    expect(screen.getByText(fixtures.transcript.status)).toBeInTheDocument();
    expect(screen.getByText("claude-sonnet-4-5")).toBeInTheDocument();
    expect(screen.getByText(fixtures.transcript.agent)).toBeInTheDocument();
    expect(screen.getByText("anthropic")).toBeInTheDocument();
    expect(screen.getByText("28,100 input")).toBeInTheDocument();
    expect(screen.getByText("19,200 cache")).toBeInTheDocument();
    expect(screen.getByText("4,100 output")).toBeInTheDocument();
    expect(screen.getByText("$0.18")).toBeInTheDocument();
    expect(screen.getByText("Harbor context")).toBeInTheDocument();
  });

  it("states when cost was not retained", () => {
    renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        costUsd: null,
        costMeasurementSource: null,
      }),
    );
    expect(screen.getByText("cost not retained")).toBeInTheDocument();
  });

  it("hides missing cost for live runs instead of claiming it was not retained", () => {
    renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        costUsd: null,
        costMeasurementSource: null,
        hideMissingCost: true,
      }),
    );
    expect(screen.queryByText("cost not retained")).not.toBeInTheDocument();
    expect(screen.queryByText("estimated")).not.toBeInTheDocument();
  });

  it("labels uploader-supplied estimates without claiming Harbor provenance", () => {
    renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        costUsd: 0.04,
        costMeasurementSource: "uploader_estimate",
      }),
    );
    expect(screen.getByText("$0.04")).toBeInTheDocument();
    expect(screen.getByText("estimated")).toBeInTheDocument();
    expect(screen.queryByText("Harbor context")).not.toBeInTheDocument();
  });

  it("shows a sub-cent uploader estimate with retained precision", () => {
    renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        costUsd: 0.0026,
        costMeasurementSource: "uploader_estimate",
        retainedMetrics: null,
      }),
    );
    expect(screen.getByText("$0.0026")).toBeInTheDocument();
    expect(screen.getByText("estimated")).toBeInTheDocument();
  });

  it("shows gateway cost bare or with partial coverage, and falls back to the estimate when null", () => {
    const { unmount } = renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        costUsd: 0.04,
        costMeasurementSource: "uploader_estimate",
        gatewayCost: { cost_usd: 2.4, cost_usd_known: 3, call_count: 3 },
      }),
    );
    expect(screen.getByText("$2.40")).toBeInTheDocument();
    expect(screen.queryByText("estimated")).not.toBeInTheDocument();
    unmount();

    const partial = renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        costUsd: null,
        costMeasurementSource: null,
        gatewayCost: { cost_usd: 0.3, cost_usd_known: 2, call_count: 3 },
      }),
    );
    expect(screen.getByText("$0.30 known (2/3 calls)")).toBeInTheDocument();
    expect(screen.queryByText("estimated")).not.toBeInTheDocument();
    partial.unmount();

    renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        costUsd: 0.04,
        costMeasurementSource: "uploader_estimate",
        gatewayCost: { cost_usd: null, cost_usd_known: 0, call_count: 3 },
      }),
    );
    expect(screen.getByText("$0.04")).toBeInTheDocument();
    expect(screen.getByText("estimated")).toBeInTheDocument();
    expect(screen.queryByText("Unknown")).not.toBeInTheDocument();
  });

  it("hides the run duration when timings are off", () => {
    const { unmount } = renderViewer(fixtures.transcript, { showTimings: true });
    expect(screen.getByText("6.5s")).toBeInTheDocument();
    unmount();

    renderViewer(fixtures.transcript, { showTimings: false });
    expect(screen.queryByText("6.5s")).not.toBeInTheDocument();
  });

  it("shows the CLI's resolved model only when it diverges from the requested one (430)", () => {
    const { unmount } = renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        model: "anthropic/sonnet",
        resolvedModel: "claude-sonnet-5",
      }),
    );
    expect(screen.getByText("→ claude-sonnet-5")).toBeInTheDocument();
    unmount();

    renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        model: "claude-sonnet-5",
        resolvedModel: "claude-sonnet-5",
      }),
    );
    expect(screen.queryByText("→ claude-sonnet-5")).not.toBeInTheDocument();
  });

  it("flags a pinned release the CLI did not run, naming both versions", () => {
    const { unmount } = renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        agentVersion: "2.1.280",
        reportedAgentVersion: "2.1.279",
        agentVersionCheck: "mismatch",
      }),
    );
    expect(
      screen.getByText("version mismatch: pinned 2.1.280, ran 2.1.279"),
    ).toBeInTheDocument();
    unmount();

    const unverified = renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        agentVersion: "0.40.0",
        agentVersionCheck: "unverified",
      }),
    );
    expect(screen.getByText("version unverified")).toBeInTheDocument();
    unverified.unmount();

    renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        agentVersion: "2.1.280",
        reportedAgentVersion: "2.1.280",
        agentVersionCheck: "match",
      }),
    );
    expect(screen.queryByText(/version mismatch/)).not.toBeInTheDocument();
    expect(screen.queryByText("version unverified")).not.toBeInTheDocument();
  });

  it("names the version a matching or unpinned trial ran, without a warning (CodeRabbit, PR 499)", () => {
    const { unmount } = renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        agentVersion: "2.1.280",
        reportedAgentVersion: "2.1.280",
        agentVersionCheck: "match",
      }),
    );
    expect(screen.getByText("version 2.1.280")).toBeInTheDocument();
    unmount();

    renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        agentVersion: "2.1.279",
        reportedAgentVersion: "2.1.279",
        agentVersionCheck: null,
      }),
    );
    expect(screen.getByText("version 2.1.279")).toBeInTheDocument();
    expect(screen.queryByText(/version mismatch|version unverified/)).not.toBeInTheDocument();
  });

  it("shows the launch snapshot's credential tier, unless it was never recorded (430)", () => {
    const { unmount } = renderViewer(
      transcriptWith(fixtures.transcript.steps, { credentialSource: "byo_oauth" }),
    );
    expect(screen.getByText("subscription")).toBeInTheDocument();
    unmount();

    renderViewer(
      transcriptWith(fixtures.transcript.steps, { credentialSource: "unknown" }),
    );
    expect(screen.queryByText("unrecorded credential")).not.toBeInTheDocument();
  });

  it("names the judge backend, model, and effort when the job ran one (430)", () => {
    const { unmount } = renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        judge: { backend: "agy", model: "gemini-3-pro", effort: "high" },
      }),
    );
    expect(screen.getByText("judge: agy · gemini-3-pro · high")).toBeInTheDocument();
    unmount();

    renderViewer(transcriptWith(fixtures.transcript.steps, { judge: null }));
    expect(screen.queryByText(/^judge:/)).not.toBeInTheDocument();
  });

  it("hides a BYOK route prefix from the transcript judge label", () => {
    renderViewer(
      transcriptWith(fixtures.transcript.steps, {
        judge: {
          backend: "openai/byok/anthropic/claude-haiku-5-5",
          model: "task_default",
          effort: "medium",
        },
      }),
    );
    const label = screen.getByTitle("Judge backend, model, and effort");
    expect(label).toHaveTextContent(
      "judge: claude-haiku-5-5 · task_default · medium",
    );
    expect(label).not.toHaveTextContent("openai/byok/");
  });
});

/**
 * The status dot is the closest thing to "running" state the component has:
 * it is derived from `transcript.status`, not from a stream. A rerender with
 * a new status is exactly what a polling or streaming host would produce, so
 * that is how it is tested.
 */
describe("derived run state", () => {
  it("pulses while running and settles when the status changes", () => {
    const running = transcriptWith(fixtures.transcript.steps, { status: "running" });
    const { container, rerender } = renderViewer(running);

    expect(screen.getByText("running")).toBeInTheDocument();
    expect(screen.getByText("$0.18")).toBeInTheDocument();
    expect(screen.queryByText(/estimated/)).not.toBeInTheDocument();
    expect(container.querySelector(".pulse-dot")).not.toBeNull();

    rerender(
      <TranscriptViewer
        instanceId="tv"
        config={config()}
        data={{ transcript: transcriptWith(fixtures.transcript.steps, { status: "complete" }) }}
        actions={{}}
        capabilities={CAPS}
      />,
    );

    expect(screen.getByText("complete")).toBeInTheDocument();
    expect(container.querySelector(".pulse-dot")).toBeNull();
  });

  it("marks an errored run distinctly from a completed one", () => {
    const { container, unmount } = renderViewer(
      transcriptWith(fixtures.transcript.steps, { status: "error" }),
    );
    expect(container.querySelector(".bg-err")).not.toBeNull();
    unmount();

    const complete = renderViewer(
      transcriptWith(fixtures.transcript.steps, { status: "complete" }),
    );
    expect(complete.container.querySelector(".bg-err")).toBeNull();
    expect(complete.container.querySelector(".bg-ok")).not.toBeNull();
  });

  it("renders a queued run with no steps as an empty state, not a blank panel", () => {
    renderViewer(transcriptWith([], { status: "queued" }));
    expect(screen.getByText("No steps recorded for this trial.")).toBeInTheDocument();
  });
});

describe("step filtering", () => {
  const steps: readonly TranscriptStep[] = [
    step({ id: "a", kind: "setup", name: "container up" }),
    step({ id: "b", kind: "reasoning", name: "plan the reconciliation" }),
    step({ id: "c", kind: "tool", name: "sheets.read" }),
    step({ id: "d", kind: "final", name: "final answer" }),
  ];

  it("shows thinking steps by default", () => {
    renderViewer(transcriptWith(steps));
    expect(screen.getByText("plan the reconciliation")).toBeInTheDocument();
  });

  it("exposes payload disclosure as a keyboard-operable button", async () => {
    const user = userEvent.setup();
    renderViewer(
      transcriptWith([
        step({
          id: "payload",
          kind: "tool",
          name: "sheets.read",
          detail: "Read the workbook",
          payload: "row 1",
        }),
      ]),
    );
    const disclosure = screen.getByRole("button", { name: /sheets\.read/i });

    expect(disclosure).toHaveAttribute("aria-expanded", "false");
    expect(disclosure).not.toHaveAttribute("aria-controls");
    await user.click(disclosure);
    expect(disclosure).toHaveAttribute("aria-expanded", "true");
    expect(document.getElementById(disclosure.getAttribute("aria-controls")!)).toHaveTextContent("row 1");
  });

  it("drops only reasoning steps when showThinking is off", () => {
    renderViewer(transcriptWith(steps), { showThinking: false });
    expect(screen.queryByText("plan the reconciliation")).not.toBeInTheDocument();
    expect(screen.getByText("container up")).toBeInTheDocument();
    expect(screen.getByText("sheets.read")).toBeInTheDocument();
    expect(screen.getByText("final answer")).toBeInTheDocument();
  });

  it("falls back to the empty state when the filter removes everything", () => {
    renderViewer(transcriptWith([step({ id: "b", kind: "reasoning" })]), {
      showThinking: false,
    });
    expect(screen.getByText("No steps recorded for this trial.")).toBeInTheDocument();
  });

  it("shows the promoted final answer only when no final step renders it", () => {
    const answer = "## Reconciled\n4 rows unmatched";
    const { rerender } = renderViewer(
      transcriptWith([step({ id: "tool", kind: "tool", name: "sheets.read" })], {
        finalAnswer: answer,
      }),
    );
    expect(screen.getByRole("heading", { name: "Reconciled" })).toBeInTheDocument();

    rerender(
      <TranscriptViewer
        instanceId="tv"
        config={config()}
        data={{
          transcript: transcriptWith(
            [step({ id: "final", kind: "final", name: "final answer", detail: answer })],
            { finalAnswer: answer },
          ),
        }}
        actions={{}}
        capabilities={CAPS}
      />,
    );
    expect(screen.getAllByRole("heading", { name: "Reconciled" })).toHaveLength(1);
  });
});

/**
 * Raw agent output (ticket 137, principal ruling round 2 item 8).
 *
 * The floor stream cuts one continuous log into chunks at whatever offset the
 * worker happened to poll. Rendering those chunks as N truncated step rows
 * turned a readable transcript into noise, and `showThinking: false` — which
 * the trial-review layout sets — hid it entirely, so every non-codex run
 * showed nothing at all.
 */
describe("raw agent output", () => {
  const raw = transcriptWith([
    step({ id: "1", kind: "output", name: "antigravity-cli", detail: "first chunk\n", payload: "first chunk\n" }),
    step({ id: "2", kind: "output", name: "antigravity-cli", detail: "second chunk\n", payload: "second chunk\n" }),
  ]);

  it("renders raw chunks inline, in sequence, never as a pane apart", () => {
    const { container } = renderViewer(raw);
    const panes = screen.getAllByLabelText("raw agent output");

    expect(panes.map((pane) => pane.textContent)).toEqual(["first chunk\n", "second chunk\n"]);
    expect(panes[0]).toHaveClass("whitespace-pre-wrap");
    expect(container.querySelector("#tv-1-output")).toBe(panes[0]);
  });

  it("survives showThinking: false, which the trial-review layout sets", () => {
    renderViewer(raw, { showThinking: false });
    expect(screen.getAllByLabelText("raw agent output")[1]?.textContent).toContain(
      "second chunk",
    );
  });

  it("keeps step rows for a structured agent and shows no raw chunk", () => {
    renderViewer(
      transcriptWith([step({ id: "t", kind: "tool", name: "sheets.read" })]),
    );
    expect(screen.getByText("sheets.read")).toBeInTheDocument();
    expect(screen.queryByLabelText("raw agent output")).not.toBeInTheDocument();
  });

  it("renders notices beside the output as rows, never as errors", () => {
    renderViewer(
      transcriptWith([
        step({ id: "1", kind: "output", detail: "output\n", payload: "output\n" }),
        step({
          id: "notice:degraded",
          kind: "setup",
          name: "Live preview degraded",
          detail: "temporarily unavailable",
        }),
      ]),
      { showThinking: false },
    );

    expect(screen.getByText("Live preview degraded")).toBeInTheDocument();
    expect(screen.queryByText("✗")).not.toBeInTheDocument();
  });
});

describe("payload expansion", () => {
  const withPayload = transcriptWith([
    step({ id: "p", kind: "tool", name: "sheets.read", payload: "A1: 48213.66" }),
    step({ id: "q", kind: "final", name: "final answer" }),
  ]);

  it("starts collapsed and expands on click", async () => {
    renderViewer(withPayload);
    expect(screen.queryByText("A1: 48213.66")).not.toBeInTheDocument();

    await userEvent.click(screen.getByText("sheets.read"));
    expect(screen.getByText("A1: 48213.66")).toBeInTheDocument();

    await userEvent.click(screen.getByText("sheets.read"));
    expect(screen.queryByText("A1: 48213.66")).not.toBeInTheDocument();
  });

  it("starts expanded when the layout says so", () => {
    renderViewer(withPayload, { expandPayloads: true });
    expect(screen.getByText("A1: 48213.66")).toBeInTheDocument();
  });

  it("scopes the payload element id to the instance, so two viewers can coexist", () => {
    const { container } = renderViewer(withPayload, { expandPayloads: true });
    expect(container.querySelectorAll("#tv-p-payload")).toHaveLength(1);
  });

  it("does not make a payload-less step look clickable", () => {
    const { container } = renderViewer(withPayload, { expandPayloads: true });
    const rows = container.querySelectorAll(".cursor-pointer");
    expect(rows).toHaveLength(1);
  });
});

/**
 * Turn-by-turn presentation (ticket 140.B).
 *
 * The grouping itself is pinned in `src/data/trajectory-turns.test.ts`; what
 * is tested here is what the three registers do on screen — prose as markdown,
 * a long tool run as one collapsed line, turn chrome only when there is more
 * than one turn.
 */
describe("turn-by-turn registers", () => {
  const toolRun = (count: number) =>
    Array.from({ length: count }, (_, index) =>
      step({ id: `t${index}`, kind: "tool", name: `bash`, detail: `cmd ${index}` }),
    );

  it("renders agent prose as markdown, not as escaped text", () => {
    renderViewer(
      transcriptWith([
        step({
          id: "p",
          kind: "final",
          name: "Final answer",
          detail: "The **reconciled** total is `48213.66`",
        }),
      ]),
    );

    expect(screen.getByText("reconciled").tagName).toBe("STRONG");
    expect(screen.getByText("48213.66").tagName).toBe("CODE");
  });

  it("gives every tool call its own line, never a count to click through", () => {
    renderViewer(transcriptWith(toolRun(20)));

    expect(screen.queryByRole("button", { name: /tool calls/ })).not.toBeInTheDocument();
    expect(screen.getByText("cmd 19")).toBeInTheDocument();
    expect(screen.getAllByLabelText("tool call")).toHaveLength(20);
  });

  it("opens a tool call's input and result on its own line, failed results in error tone", async () => {
    renderViewer(
      transcriptWith([
        step({
          id: "c",
          kind: "tool",
          name: "list_files",
          detail: "path=/",
          input: '{\n  "path": "/"\n}',
          result: "[error] Internal error: pattern missing",
          failed: true,
        }),
      ]),
    );

    expect(screen.getByText("failed")).toBeInTheDocument();
    expect(screen.queryByText(/pattern missing/)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /list_files/ }));
    expect(screen.getByText(/pattern missing/)).toBeInTheDocument();
    expect(screen.getByText("result · failed")).toHaveClass("text-err");
  });

  it("says a converted call has no result even though its input fills the payload (Codex, PR 420)", () => {
    renderViewer(
      transcriptWith([
        step({
          id: "c",
          kind: "tool",
          name: "list_files",
          detail: "path=/",
          input: '{"path":"/"}',
          payload: '{"path":"/"}',
        }),
        step({ id: "d", kind: "tool", name: "legacy", detail: "x", payload: "input and result together" }),
      ]),
    );

    expect(screen.getAllByText("no result")).toHaveLength(1);
  });

  it("counts a redelivered step whose result grew as an unseen update (Codex, PR 420)", () => {
    // jsdom has no scrolling element, so the viewer cannot be following the
    // tail; every update lands on the pill, which is the case under test.
    const call = step({ id: "c", kind: "tool", name: "run", detail: "make", input: "make", result: "1" });
    const view = (steps: TranscriptStep[]) => (
      <TranscriptViewer
        instanceId="tv"
        config={config()}
        data={{ transcript: transcriptWith(steps, { status: "running" }) }}
        actions={{}}
        capabilities={CAPS}
      />
    );
    const { rerender } = render(view([call]));
    expect(screen.queryByText(/new step/)).not.toBeInTheDocument();

    rerender(view([{ ...call, result: "1\n2\n3" }]));

    expect(screen.getByText(/1 new step/)).toBeInTheDocument();
  });

  it("follows the overflow ancestor that only starts scrolling once rows arrive (Codex, PR 420)", () => {
    const panel = document.createElement("div");
    panel.style.overflowY = "auto";
    document.body.appendChild(panel);
    const size = (scrollHeight: number) => {
      Object.defineProperty(panel, "scrollHeight", { configurable: true, value: scrollHeight });
      Object.defineProperty(panel, "clientHeight", { configurable: true, value: 400 });
    };
    size(400); // nothing to scroll yet at mount
    boxLayout(panel);
    const rows = (n: number) =>
      Array.from({ length: n }, (_, i) =>
        step({ id: `c${i}`, kind: "tool", name: "run", detail: `cmd ${i}`, input: "x", result: "y" }),
      );
    const view = (n: number) => (
      <TranscriptViewer
        instanceId="tv"
        config={config()}
        data={{ transcript: transcriptWith(rows(n), { status: "running" }) }}
        actions={{}}
        capabilities={CAPS}
      />
    );
    const { rerender, unmount } = render(view(2), { container: panel });

    size(1000); // the panel now overflows; the reader scrolls up
    panel.scrollTop = 0;
    fireEvent.scroll(panel);
    rerender(view(3));

    expect(screen.getByText(/1 new step/)).toBeInTheDocument();
    unmount();
    panel.remove();
  });

  it("opens a running transcript at its tail, not its oldest rows (Codex, PR 420 r2)", () => {
    const panel = document.createElement("div");
    panel.style.overflowY = "auto";
    document.body.appendChild(panel);
    Object.defineProperty(panel, "scrollHeight", { configurable: true, value: 1000 });
    Object.defineProperty(panel, "clientHeight", { configurable: true, value: 400 });
    let top = 0;
    Object.defineProperty(panel, "scrollTop", {
      configurable: true,
      get: () => top,
      set: (value: number) => {
        top = value;
      },
    });
    boxLayout(panel);
    const rows = Array.from({ length: 30 }, (_, i) =>
      step({ id: `c${i}`, kind: "tool", name: "run", detail: `cmd ${i}`, input: "x", result: "y" }),
    );
    const { unmount } = render(
      <TranscriptViewer
        instanceId="tv"
        config={config()}
        data={{ transcript: transcriptWith(rows, { status: "running" }) }}
        actions={{}}
        capabilities={CAPS}
      />,
      { container: panel },
    );

    expect(top).toBe(1000);
    unmount();
    panel.remove();
  });

  it("keeps two turns apart when the only agent row between them is hidden thinking (Codex, PR 420 r2)", () => {
    renderViewer(
      transcriptWith([
        step({ id: "1", kind: "setup", name: "User request" }),
        step({ id: "2", kind: "reasoning", name: "thinking", detail: "hmm" }),
        step({ id: "3", kind: "setup", name: "User request" }),
        step({ id: "4", kind: "final", name: "Final answer", detail: "done" }),
      ]),
      { showThinking: false },
    );

    expect(screen.getByText("turn 1")).toBeInTheDocument();
    expect(screen.getByText("turn 2")).toBeInTheDocument();
    expect(screen.queryByText("hmm")).not.toBeInTheDocument();
  });

  it("lets adjacent raw chunks read as one text, cut mid-word or not (Codex, PR 420 r3)", () => {
    renderViewer(
      transcriptWith([
        step({ id: "1", kind: "output", name: "pi", detail: "hel", payload: "hel" }),
        step({ id: "2", kind: "output", name: "pi", detail: "lo\n", payload: "lo\n" }),
      ]),
    );

    const panes = screen.getAllByLabelText("raw agent output");
    expect(panes).toHaveLength(2);
    expect(panes[0]?.parentElement).toBe(panes[1]?.parentElement);
    expect(panes[0]?.parentElement?.textContent).toBe("hello\n");
    expect(panes[0]).toHaveClass("inline");
  });

  it("shows timings on raw output like every other row (Codex, PR 420 r3)", () => {
    renderViewer(
      transcriptWith([
        step({ id: "1", kind: "output", name: "pi", detail: "x\n", payload: "x\n", durationMs: 2400 }),
      ]),
    );

    expect(screen.getByText("2.4s")).toBeInTheDocument();
  });

  it("keeps following when the terminal trajectory lands with more rows (Codex, PR 420 r3)", () => {
    const rows = (n: number, status: Transcript["status"]) =>
      transcriptWith(
        Array.from({ length: n }, (_, i) =>
          step({ id: `c${i}`, kind: "tool", name: "run", detail: `cmd ${i}`, input: "x", result: "y" }),
        ),
        { status },
      );
    const view = (t: Transcript) => (
      <TranscriptViewer instanceId="tv" config={config()} data={{ transcript: t }} actions={{}} capabilities={CAPS} />
    );
    const { rerender } = render(view(rows(1, "running")));
    expect(screen.queryByText(/new step/)).not.toBeInTheDocument();

    rerender(view(rows(3, "complete")));

    expect(screen.getByText(/2 new steps/)).toBeInTheDocument();
  });

  it("notices a redelivered step whose content changed but not its length (Codex, PR 420 r3)", () => {
    const call = (result: string) =>
      transcriptWith(
        [step({ id: "c", kind: "tool", name: "run", detail: "make", input: "make", result })],
        { status: "running" },
      );
    const view = (t: Transcript) => (
      <TranscriptViewer instanceId="tv" config={config()} data={{ transcript: t }} actions={{}} capabilities={CAPS} />
    );
    const { rerender } = render(view(call("ok!")));
    expect(screen.queryByText(/new step/)).not.toBeInTheDocument();

    rerender(view(call("err")));

    expect(screen.getByText(/1 new step/)).toBeInTheDocument();
  });

  it("marks thinking with the brain and opens it on its line", async () => {
    renderViewer(
      transcriptWith([
        step({ id: "r", kind: "reasoning", name: "thinking", detail: "look **first**" }),
      ]),
    );

    expect(screen.getByLabelText("thinking")).toBeInTheDocument();
    expect(screen.queryByText("first")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /thinking/ }));
    expect(screen.getByText("first").tagName).toBe("STRONG");
  });

  it("marks the user's request and the agent's words with their own icons", () => {
    renderViewer(
      transcriptWith([
        step({ id: "u", kind: "setup", name: "User request" }),
        step({ id: "s", kind: "setup", name: "System context" }),
        step({ id: "a", kind: "think", name: "Agent", detail: "on it" }),
      ]),
    );

    expect(screen.getByLabelText("user")).toBeInTheDocument();
    expect(screen.getByLabelText("system context")).toBeInTheDocument();
    expect(screen.getByLabelText("agent message")).toBeInTheDocument();
  });

  it("shows turn chrome only once a second turn exists, or while running", () => {
    const single = renderViewer(
      transcriptWith([
        step({ id: "1", kind: "setup", name: "User request" }),
        step({ id: "2", kind: "tool", name: "bash" }),
      ]),
    );
    expect(screen.queryByText("turn 1")).not.toBeInTheDocument();
    single.unmount();

    const live = renderViewer(
      transcriptWith(
        [
          step({ id: "1", kind: "setup", name: "User request" }),
          step({ id: "2", kind: "tool", name: "bash" }),
        ],
        { status: "running" },
      ),
    );
    expect(screen.getByText("turn 1")).toBeInTheDocument();
    live.unmount();

    renderViewer(
      transcriptWith([
        step({ id: "1", kind: "setup", name: "User request" }),
        step({ id: "2", kind: "tool", name: "bash" }),
        step({ id: "3", kind: "setup", name: "User request" }),
        step({ id: "4", kind: "final", name: "Final answer", detail: "done" }),
      ]),
    );
    expect(screen.getByText("turn 1")).toBeInTheDocument();
    expect(screen.getByText("turn 2")).toBeInTheDocument();
  });

  it("keeps a prose step's payload one click away", async () => {
    renderViewer(
      transcriptWith([
        step({ id: "p", kind: "think", name: "Agent", detail: "planning", payload: "raw thought" }),
      ]),
    );

    expect(screen.queryByText("raw thought")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "+ detail" }));
    expect(screen.getByText("raw thought")).toBeInTheDocument();
  });

  it("names the lane, phase and parser tier in the strip and shows the failure strip", () => {
    renderViewer(
      transcriptWith([step({ id: "t", kind: "tool", name: "bash" })], {
        lane: "gcpbatch",
        phase: "agent",
        liveTier: "incremental",
        attemptFailure: {
          phase: "agent",
          code: "agent_never_reached_model",
          message: "gateway returned 502",
          retryable: true,
        },
      }),
    );

    expect(screen.getByText("gcpbatch")).toBeInTheDocument();
    expect(screen.getByText("agent phase")).toBeInTheDocument();
    expect(screen.getByText("parsed")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(
      /agent attempt failed.*agent_never_reached_model: gateway returned 502.*retryable/,
    );
  });
});

describe("per-step metadata", () => {
  const steps = [
    step({ id: "a", kind: "tool", name: "sheets.read", durationMs: 2400, tokens: { input: 900, output: 620 } }),
  ];

  it("hides token counts by default and shows them when configured", () => {
    const { unmount } = renderViewer(transcriptWith(steps));
    expect(screen.queryByText("900↓ 620↑")).not.toBeInTheDocument();
    unmount();

    renderViewer(transcriptWith(steps), { showTokens: true });
    expect(screen.getByText("900↓ 620↑")).toBeInTheDocument();
  });

  it("formats step durations through formatDuration", () => {
    renderViewer(transcriptWith(steps));
    expect(screen.getByText("2.4s")).toBeInTheDocument();
  });

  it("shows a dash, not 0ms, when the source carried no timestamps", () => {
    renderViewer({ ...transcriptWith(steps), durationMs: 0 });
    expect(screen.queryByText("0ms")).not.toBeInTheDocument();
    expect(screen.getAllByText("—").length).toBeGreaterThan(0);
  });

  it("omits token counts for a step that carries none, even when configured", () => {
    renderViewer(transcriptWith([step({ id: "n", kind: "think" })]), {
      showTokens: true,
    });
    expect(screen.queryByText(/↓/)).not.toBeInTheDocument();
  });
});

describe("long messages", () => {
  const secret = `sk-ant-api03-${"Q".repeat(40)}`;

  it("shows the whole user request, 121,527 bytes, when its context is expanded", async () => {
    const request = `${"r".repeat(121_000)} tail-of-request`;
    renderViewer(transcriptWith([
      step({ id: "u", kind: "setup", name: "User request", detail: "Context collapsed", payload: request }),
    ]));
    expect(screen.queryByText(/tail-of-request/)).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "+ context" }));

    expect(document.getElementById("tv-u-payload")?.textContent).toBe(request);
    expect(screen.queryByText(/omitted/)).not.toBeInTheDocument();
  });

  it("shows the whole tool result when the row is expanded, masking only credentials", async () => {
    const result = `${"o".repeat(95_521)} ${secret} end`;
    renderViewer(transcriptWith([
      step({ id: "t", kind: "tool", name: "shell", detail: "ls", input: "ls -la", result }),
    ]));

    await userEvent.click(screen.getByRole("button", { name: /shell/ }));

    const shown = Array.from(document.querySelectorAll("pre")).at(-1)?.textContent ?? "";
    expect(shown).toContain("end");
    expect(shown).not.toContain(secret);
    expect(shown).toContain("«redacted:anthropic-api-key»");
    expect(shown.length).toBeGreaterThan(95_521);
  });

  it("masks a credential-shaped row name in every row kind, collapsed", () => {
    renderViewer(transcriptWith([
      step({ id: "s", kind: "setup", name: `setup ${secret}`, detail: "d" }),
      step({ id: "t", kind: "tool", name: `tool ${secret}`, detail: "ls", input: "ls" }),
      step({ id: "r", kind: "reasoning", name: `reason ${secret}`, detail: "why" }),
      step({ id: "m", kind: "think", name: `say ${secret}`, detail: "hi" }),
    ]));
    expect(document.body.textContent).not.toContain(secret);
  });

  it("does not mask a collapsed row's body", () => {
    const result = `x ${secret}`;
    renderViewer(transcriptWith([
      step({ id: "t", kind: "tool", name: "shell", detail: "ls", input: "ls", result }),
    ]));
    expect(document.body.textContent).not.toContain(secret);
    expect(document.body.textContent).not.toContain("redacted:");
  });

  it("masks agent prose when it mounts", () => {
    renderViewer(transcriptWith([
      step({ id: "m", kind: "think", name: "Agent", detail: `used ${secret}` }),
    ]));
    expect(document.body.textContent).not.toContain(secret);
    expect(document.body.textContent).toContain("redacted:anthropic-api-key");
  });

  it("masks raw agent output when it mounts", () => {
    renderViewer(transcriptWith([
      step({ id: "o", kind: "output", name: "agent", detail: `export KEY=${secret}`, payload: `export KEY=${secret}` }),
    ]));
    expect(document.body.textContent).not.toContain(secret);
    expect(document.body.textContent).toContain("redacted:anthropic-api-key");
  });

  it("masks an expanded setup payload, an opened reasoning row and a tool input", async () => {
    renderViewer(transcriptWith([
      step({ id: "u", kind: "setup", name: "User request", detail: "Context collapsed", payload: `key ${secret}` }),
      step({ id: "r", kind: "reasoning", name: "thinking", detail: `try ${secret}` }),
      step({ id: "t", kind: "tool", name: "shell", detail: "env", input: `KEY=${secret}`, result: "ok" }),
    ]));
    await userEvent.click(screen.getByRole("button", { name: "+ context" }));
    await userEvent.click(screen.getByRole("button", { name: /thinking/ }));
    await userEvent.click(screen.getByRole("button", { name: /shell/ }));
    expect(document.body.textContent).not.toContain(secret);
    expect(document.body.textContent?.match(/redacted:anthropic-api-key/g)).toHaveLength(3);
  });

  it("masks the promoted final answer", () => {
    renderViewer(transcriptWith([step({ id: "t", kind: "tool", name: "read" })], { finalAnswer: `done ${secret}` }));
    expect(document.body.textContent).not.toContain(secret);
    expect(document.body.textContent).toContain("redacted:anthropic-api-key");
  });

  it("shows prose over 64 KiB whole and masked in a plain scrolling box", () => {
    const detail = `${"p".repeat(70_000)} ${secret} tail`;
    renderViewer(transcriptWith([step({ id: "m", kind: "think", name: "Agent", detail })]));
    const box = Array.from(document.querySelectorAll("pre")).find((pre) => pre.textContent?.includes("tail"));
    expect(box).toBeDefined();
    expect(box!.textContent).not.toContain(secret);
    expect(box!.textContent).toContain("«redacted:anthropic-api-key»");
    expect(box!.textContent!.length).toBeGreaterThan(70_000);
  });

  it("counts a collapsed result's lines once, not again on every re-render", () => {
    const transcript = transcriptWith([
      step({ id: "big", kind: "tool", name: "shell", result: "line\n".repeat(10_000) }),
    ]);
    const view = renderViewer(transcript);
    expect(screen.getByText("10001 lines")).toBeInTheDocument();
    const indexOf = vi.spyOn(String.prototype, "indexOf");
    try {
      view.rerender(
        <TranscriptViewer
          instanceId="tv"
          config={config()}
          data={{ transcript: { ...transcript } }}
          actions={{}}
          capabilities={CAPS}
        />,
      );
      expect(indexOf.mock.calls.length).toBeLessThan(1_000);
    } finally {
      indexOf.mockRestore();
    }
  });

  it("draws a raw-output run split across segments as one panel", () => {
    const chunks = Array.from({ length: 250 }, (_, i) =>
      step({ id: `o${i}`, kind: "output", detail: `line ${i}\n`, durationMs: 10 }),
    );
    renderViewer(transcriptWith(chunks));
    const slices = document.querySelectorAll("[data-output-slice]");
    expect(slices).toHaveLength(2);
    const markers = [...document.querySelectorAll("span")].filter((s) => s.textContent === "›");
    expect(markers.filter((m) => !m.classList.contains("invisible"))).toHaveLength(1);
    expect([...slices].filter((s) => s.classList.contains("border-b"))).toHaveLength(1);
  });

  it("server-renders only the first viewport of a completed transcript", () => {
    const rows = Array.from({ length: 3_000 }, (_, i) =>
      step({ id: `t${i}`, kind: "tool", name: "read", detail: `/${i}`, result: "ok" }),
    );
    const html = renderToString(
      <TranscriptViewer
        instanceId="tv"
        config={config()}
        data={{ transcript: transcriptWith(rows) }}
        actions={{}}
        capabilities={CAPS}
      />,
    );
    expect(html.match(/aria-expanded/g)).toHaveLength(200);
  });

  it("mounts only the rows near the screen, and the rest as they come into view", () => {
    const observers: { callback: IntersectionObserverCallback; targets: Element[] }[] = [];
    /** An observer the test fires by hand: it records what it watches. */
    class FakeObserver {
      targets: Element[] = [];
      /** Keep the callback and register this observer with the test. */
      constructor(public callback: IntersectionObserverCallback) {
        observers.push(this);
      }
      /** Record a watched element. */
      observe(target: Element) {
        this.targets.push(target);
      }
      /** Nothing to release. */
      disconnect() {}
      /** Nothing to release. */
      unobserve() {}
      /** No queued entries. */
      takeRecords() {
        return [];
      }
    }
    vi.stubGlobal("IntersectionObserver", FakeObserver);
    try {
      const rows = Array.from({ length: 3_000 }, (_, i) =>
        step({ id: `t${i}`, kind: "tool", name: "read", detail: `/${i}`, result: "ok" }),
      );
      renderViewer(transcriptWith(rows));
      // Completed transcripts start at the first segment; later evidence waits for viewport intent.
      expect(document.querySelectorAll("button[aria-expanded]")).toHaveLength(200);
      expect(screen.queryByRole("button", { name: /\/2999/ })).toBeNull();
      expect(screen.queryByRole("button", { name: /read\/1500ok/ })).toBeNull();
      // Mounted segments are observed too; fire the one watching a placeholder.
      const near = observers.find((o) => o.targets.some((t) => t.getAttribute("aria-hidden") === "true"))!;
      act(() => {
        near.callback(
          [{ isIntersecting: true, target: near.targets[0]! } as IntersectionObserverEntry],
          near as unknown as IntersectionObserver,
        );
      });
      expect(document.querySelectorAll("button[aria-expanded]")).toHaveLength(400);
      act(() => near.callback([{ isIntersecting: false, target: near.targets[0]! } as IntersectionObserverEntry], near as unknown as IntersectionObserver));
      expect(document.querySelectorAll("button[aria-expanded]")).toHaveLength(200);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("counts each turn's header in an off-screen segment's placeholder", () => {
    vi.stubGlobal("IntersectionObserver", class {
      /** Nothing to watch. */
      observe() {}
      /** Nothing to release. */
      disconnect() {}
    });
    try {
      const steps = Array.from({ length: 900 }, (_, i) => [
        step({ id: `u${i}`, kind: "setup", name: "User request", detail: `ask ${i}` }),
        step({ id: `t${i}`, kind: "tool", name: "read", detail: `/${i}`, result: "ok" }),
      ]).flat();
      renderViewer(transcriptWith(steps));
      const middle = segmentTimeline(outlineTrajectory(steps).turns)[1]!;
      const placeholder = document.querySelector<HTMLElement>('div[aria-hidden="true"][style]')!;
      expect(middle.parts.length).toBeGreaterThan(50);
      expect(placeholder.style.height).toBe(`${(middle.lineCount + middle.parts.length) * 32}px`);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("lets a former live tail fall back to a placeholder unless it was seen", () => {
    /** An observer that never reports an intersection. */
    class QuietObserver {
      /** Nothing to watch. */
      observe() {}
      /** Nothing to release. */
      disconnect() {}
      /** Nothing to release. */
      unobserve() {}
      /** No queued entries. */
      takeRecords() {
        return [];
      }
    }
    vi.stubGlobal("IntersectionObserver", QuietObserver);
    try {
      const rows = (n: number) =>
        Array.from({ length: n }, (_, i) =>
          step({ id: `t${i}`, kind: "tool", name: "read", detail: `/${i}`, result: "ok" }),
        );
      const view = renderViewer(transcriptWith(rows(600), { status: "running" }));
      expect(screen.getByRole("button", { name: /read\/500ok/ })).toBeInTheDocument();
      view.rerender(
        <TranscriptViewer instanceId="tv" config={config()} data={{ transcript: transcriptWith(rows(1_000), { status: "running" }) }} actions={{}} capabilities={CAPS} />,
      );
      // Rows 400-599 were the tail; now a middle segment nobody scrolled to.
      expect(screen.queryByRole("button", { name: /read\/500ok/ })).toBeNull();
      expect(screen.getByRole("button", { name: /read\/999ok/ })).toBeInTheDocument();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("renders 3,000 rows and every collapsed row mounts only its label", () => {
    const rows = Array.from({ length: 3_000 }, (_, i) =>
      step({ id: `t${i}`, kind: "tool", name: "read", detail: `/${i}`, input: `{"p":${i}}`, result: "body ".repeat(1000) }),
    );
    renderViewer(transcriptWith(rows));
    expect(document.querySelectorAll("button[aria-expanded]")).toHaveLength(3_000);
    expect(document.querySelectorAll("pre")).toHaveLength(0);
  });

  it("never scans a collapsed result whole to key live updates", () => {
    const result = "r".repeat(2_000_000);
    const charCodeAt = vi.spyOn(String.prototype, "charCodeAt");
    try {
      renderViewer(transcriptWith([step({ id: "big", kind: "tool", name: "shell", result })]));
      expect(charCodeAt.mock.calls.length).toBeLessThan(100_000);
    } finally {
      charCodeAt.mockRestore();
    }
  });
});

describe("thinking tokens and thinking row button affordance", () => {
  it("shows thinking tokens in header when reported and omits them when null", () => {
    const { rerender } = renderViewer(
      transcriptWith([step({ id: "1", kind: "think", name: "Agent", detail: "hi" })], {
        tokens: { input: 1000, cache: 200, output: 150, thinking: 12480 },
      }),
    );
    expect(screen.getByText("12,480 thinking")).toBeInTheDocument();

    rerender(
      <TranscriptViewer
        instanceId="tv"
        config={config()}
        data={{
          transcript: transcriptWith(
            [step({ id: "1", kind: "think", name: "Agent", detail: "hi" })],
            { tokens: { input: 1000, cache: 200, output: 150, thinking: null } },
          ),
        }}
        actions={{}}
        capabilities={CAPS}
      />,
    );
    expect(screen.queryByText(/thinking/i)).not.toBeInTheDocument();
  });

  it("shows per-step thinking tokens when positive and omits them when unreported", () => {
    renderViewer(
      transcriptWith([
        step({
          id: "s1",
          kind: "think",
          name: "Agent",
          detail: "with thought tokens",
          tokens: { input: 300, output: 80, thinking: 43 },
        }),
        step({
          id: "s2",
          kind: "think",
          name: "Agent",
          detail: "without thought tokens",
          tokens: { input: 200, output: 40 },
        }),
      ]),
      { showTokens: true },
    );
    expect(screen.getByText(/300↓ 80↑ 43 thinking/)).toBeInTheDocument();
    expect(screen.getByText("200↓ 40↑")).toBeInTheDocument();
    expect(screen.queryByText(/0 thinking/)).not.toBeInTheDocument();
  });

  it("shows a reported zero thinking count on its row, as input and output show theirs", () => {
    // Claude Code writes output_tokens_details.thinking_tokens: 0 on every turn.
    renderViewer(
      transcriptWith([
        step({ id: "s1", kind: "think", name: "Agent", detail: "no thinking", tokens: { input: 0, output: 12, thinking: 0 } }),
      ]),
      { showTokens: true },
    );
    expect(screen.getByText("0↓ 12↑ 0 thinking")).toBeInTheDocument();
  });

  it("renders thinking-only step tokens without fabricating zero input or output counts", () => {
    renderViewer(
      transcriptWith([
        step({
          id: "s-only",
          kind: "think",
          name: "Agent",
          detail: "thinking only",
          tokens: { thinking: 43 },
        }),
      ]),
      { showTokens: true },
    );
    expect(screen.getByText("43 thinking")).toBeInTheDocument();
    expect(screen.queryByText(/0↓|0↑/)).not.toBeInTheDocument();
  });

  it("renders a visibly styled button to expand collapsed reasoning rows", async () => {
    const user = userEvent.setup();
    renderViewer(
      transcriptWith([
        step({
          id: "r1",
          kind: "reasoning",
          name: "thinking",
          detail: "Verify every column sum before answering.",
          tokens: { input: 300, output: 80, thinking: 43 },
        }),
      ]),
    );
    const toggle = screen.getByRole("button", { name: /thinking/i });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle.className).toContain("cursor-pointer");
    expect(toggle).toHaveTextContent("Show");
    expect(screen.queryByText("Verify every column sum before answering.")).not.toBeInTheDocument();

    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(toggle).toHaveTextContent("Hide");
    expect(screen.getByText("Verify every column sum before answering.")).toBeInTheDocument();
  });
});

describe("images in agent prose", () => {
  it("never loads one the trace text points at", () => {
    renderViewer(transcriptWith([], { finalAnswer: "![shot](https://example.test/p.png)" }));
    expect(screen.getByText("[image: shot]")).toBeInTheDocument();
    expect(document.querySelector("img[src]")).toBeNull();
  });
});

describe("a cancelled row", () => {
  it.each(["think", "tool", "reasoning", "setup", "output"] as const)("says so in the warning color on a %s row", (kind) => {
    renderViewer(transcriptWith([step({ id: "cut", kind, cancelled: true }), step({ id: "whole", kind })]));

    expect(screen.getAllByText("cancelled")).toHaveLength(1);
    expect(screen.getByText("cancelled")).toHaveClass("text-warn");
  });
});

describe("a team run", () => {
  const NO_STEPS = "No steps recorded for this trial.";
  const ending = { teamEnded: "timeout", exceptionType: "AgentTimeoutError", message: "Agent execution timed out after 1800.0 seconds" };
  const team = (over: Partial<Transcript>) => transcriptWith([], { agent: "team-harness", model: null, ...over });

  it("says how it ended, and does not claim its seats recorded no steps", () => {
    renderViewer(team({ ending }));
    expect(screen.getByRole("status", { name: "Run ended" }))
      .toHaveTextContent("timeout · AgentTimeoutError: Agent execution timed out after 1800.0 seconds");
    expect(screen.queryByText(NO_STEPS)).not.toBeInTheDocument();
  });

  it.each([
    [{ teamEnded: "stop-rule finished", exceptionType: null, message: null }, "stop-rule finished"],
    [{ teamEnded: null, exceptionType: "AgentTimeoutError", message: null }, "AgentTimeoutError"],
  ])("shows only what was recorded (%o)", (recorded, text) => {
    renderViewer(team({ ending: recorded }));
    expect(screen.getByRole("status", { name: "Run ended" }).textContent).toBe(`run ended${text}`);
  });

  it.each([
    [{ teamEnded: "stop-rule finished", exceptionType: null, message: "boom" }, "text-warn"],
    [{ teamEnded: "stop-rule finished", exceptionType: null, message: null }, "text-accent"],
  ])("warns for an ending with an exception's message, typed or not (%o)", (recorded, tone) => {
    renderViewer(team({ ending: recorded }));
    expect(screen.getByText("run ended")).toHaveClass(tone);
  });

  it.each(["timeout", "timed_out", "failed", "stopped by a rule added later"])("warns for a run that ended %s with no exception recorded", (teamEnded) => {
    renderViewer(team({ ending: { teamEnded, exceptionType: null, message: null } }));
    expect(screen.getByText("run ended")).toHaveClass("text-warn");
  });

  it("shows no ending line when nothing was recorded", () => {
    renderViewer(team({ ending: { teamEnded: null, exceptionType: null, message: null } }));
    expect(screen.queryByRole("status", { name: "Run ended" })).not.toBeInTheDocument();
  });
});

/** Calls *seen* in the commit, after the children's layout effects and before any plain effect. */
function Commit({ seen, children }: { seen: () => void; children: ReactNode }) {
  useLayoutEffect(/** Look at what the commit left. */ () => { seen(); });
  return children;
}

describe("a reader at the newest step", () => {
  afterEach(() => vi.unstubAllGlobals());

  /** A 400 px panel holding 1000 px, of which the last *below* px are under the transcript; scrolls as a browser would. */
  function openInPanel(status: Transcript["status"], committed?: (panel: HTMLElement) => void, below = 0) {
    const size = { scrollHeight: 1000, clientHeight: 400 };
    const panel = document.createElement("div");
    panel.style.overflowY = "auto";
    document.body.appendChild(panel);
    for (const name of ["scrollHeight", "clientHeight"] as const) {
      Object.defineProperty(panel, name, { configurable: true, get: () => size[name] });
    }
    boxLayout(panel, () => below);
    /** The viewer showing *count* tool steps, in state *now*; *final* labels the last as the answer. */
    const view = (count: number, now: Transcript["status"], final = false, shown: Partial<Transcript> = {}) => (
      <Commit seen={() => committed?.(panel)}>
        <TranscriptViewer
          instanceId="tv"
          config={config()}
          data={{ transcript: transcriptWith(Array.from({ length: count }, (_, i) =>
            step({ id: `c${i}`, kind: final && i === count - 1 ? "final" : "tool", name: "run", detail: `cmd ${i}`, input: "x", result: "y" })), { status: now, ...shown }) }}
          actions={{}}
          capabilities={CAPS}
        />
      </Commit>
    );
    const { rerender } = render(view(1, status), { container: panel });
    /** The view is at *top* and the page reads that scroll. */
    const scrolled = (top: number) => act(() => { panel.scrollTop = top; fireEvent.scroll(panel); });
    /** Draw it again with *count* steps. */
    const steps = (count: number, now = status, final = false, shown: Partial<Transcript> = {}) => rerender(view(count, now, final, shown));
    return { panel, size, scrolled, steps };
  }

  it("is put back on it when the run ends and the panel gets shorter", () => {
    const resized = sizeWatcher();
    const { panel, size, scrolled, steps } = openInPanel("running");
    scrolled(600);
    steps(1, "complete");
    size.clientHeight = 360;
    resized(panel);
    expect(panel.scrollTop).toBe(1000);
  });

  it("is left where they are when they had scrolled up and the panel gets shorter", () => {
    const resized = sizeWatcher();
    const { panel, size, scrolled } = openInPanel("running");
    scrolled(600);
    scrolled(100);
    size.clientHeight = 360;
    resized(panel);
    expect(panel.scrollTop).toBe(100);
  });

  it("is not moved in an ended transcript opened at its start", () => {
    const resized = sizeWatcher();
    const { panel, size } = openInPanel("complete");
    size.clientHeight = 360;
    resized(panel);
    expect(panel.scrollTop).toBe(0);
  });

  it("is put on the end in the same commit that ends the run, though no step was added", () => {
    let atCommit = -1;
    const { size, scrolled, steps } = openInPanel("running", (panel) => { atCommit = panel.scrollTop; });
    scrolled(600);
    // The run-end header and a loading line change the height; the browser reports its own scroll after the commit.
    size.scrollHeight = 1046;
    steps(1, "complete");
    expect(atCommit).toBe(1046);
    expect(screen.queryByText(/new step/)).not.toBeInTheDocument();
  });

  it("follows the steps that land after the run has ended", () => {
    const { panel, size, scrolled, steps } = openInPanel("running");
    scrolled(600);
    steps(1, "complete");
    size.scrollHeight = 1200;
    steps(3, "complete");
    expect(panel.scrollTop).toBe(1200);
  });

  it("is left alone when the run ends and they had scrolled up", () => {
    const { panel, size, scrolled, steps } = openInPanel("running");
    scrolled(600);
    scrolled(100);
    size.scrollHeight = 1046;
    steps(1, "complete");
    expect(panel.scrollTop).toBe(100);
    expect(screen.queryByText(/new step/)).not.toBeInTheDocument();
  });

  it.each([["at the end", 600, 1005], ["scrolled up", 100, 100]])(
    "keeps a reader %s when a step is relabelled after the run has ended, counting nothing new", (_name, top, after) => {
      const { panel, size, scrolled, steps } = openInPanel("running");
      scrolled(600);
      scrolled(top);
      steps(1, "complete");
      // The stream's last frame names the answer: the same rows, one of them taller.
      size.scrollHeight = 1005;
      steps(1, "complete", true);
      expect(panel.scrollTop).toBe(after);
      expect(screen.queryByText(/new step/)).not.toBeInTheDocument();
    });

  it.each([
    ["at the end, another trial", 600, { trialId: "trial-b" }, 1000, false],
    ["scrolled up, another trial", 100, { trialId: "trial-b" }, 100, false],
    ["at the end, the stored trial of the run it streamed", 600, { trialId: "trial-b", continues: fixtures.transcript.trialId }, 1200, false],
    ["scrolled up, the stored trial of the run it streamed", 100, { trialId: "trial-b", continues: fixtures.transcript.trialId }, 100, true],
  ])("follows only the run it watched, a reader %s", (_name, top, next, after, counted) => {
    const { panel, size, scrolled, steps } = openInPanel("running");
    scrolled(600);
    scrolled(top);
    steps(1, "complete");
    size.scrollHeight = 1200;
    steps(3, "complete", false, next);
    expect(panel.scrollTop).toBe(after);
    expect(Boolean(screen.queryByText(/new step/))).toBe(counted);
  });

  it.each([["ended", "complete"], ["still running", "running"]] as const)(
    "counts nothing of another trial as new, one that has %s", (_name, now) => {
      const { scrolled, steps } = openInPanel("running");
      scrolled(600);
      scrolled(100);
      steps(3);
      expect(screen.getByText(/2 new steps/)).toBeInTheDocument();
      steps(5, now, false, { trialId: "trial-b" });
      expect(screen.queryByText(/new step/)).not.toBeInTheDocument();
    });

  it("is still followed when steps land before the scroll of the last write is read", () => {
    const { panel, size, scrolled, steps } = openInPanel("running");
    scrolled(600);
    size.scrollHeight = 1200;
    scrolled(600);
    steps(2);
    expect(panel.scrollTop).toBe(1200);
    expect(screen.queryByText(/new step/)).not.toBeInTheDocument();
  });

  it("is let go by a small scroll up, and followed again only from the end", () => {
    const { panel, size, scrolled, steps } = openInPanel("running");
    scrolled(600);
    scrolled(550);
    steps(2);
    expect(panel.scrollTop).toBe(550);
    scrolled(560);
    steps(3);
    expect(panel.scrollTop).toBe(560);
    expect(screen.getByText(/2 new steps/)).toBeInTheDocument();
    scrolled(600);
    size.scrollHeight = 1100;
    steps(4);
    expect(panel.scrollTop).toBe(1100);
    expect(screen.queryByText(/new step/)).not.toBeInTheDocument();
  });

  it("is put on the transcript's end, not the box's, when the box holds more under it", () => {
    const { panel, size, steps } = openInPanel("running", undefined, 300);
    expect(panel.scrollTop).toBe(300);
    size.scrollHeight = 1200;
    steps(2);
    expect(panel.scrollTop).toBe(500);
  });

  it("is not pulled back once they scrolled past the transcript, and followed again from its end", () => {
    const { panel, size, scrolled, steps } = openInPanel("running", undefined, 300);
    scrolled(600);
    size.scrollHeight = 1200;
    steps(2);
    expect(panel.scrollTop).toBe(600);
    scrolled(500);
    size.scrollHeight = 1400;
    steps(3);
    expect(panel.scrollTop).toBe(700);
  });

  it("is put back on the transcript's end when a box holding more under it changes size", () => {
    const resized = sizeWatcher();
    const { panel, size } = openInPanel("running", undefined, 300);
    size.clientHeight = 360;
    resized(panel);
    expect(panel.scrollTop).toBe(340);
  });

  it("is taken to the transcript's end, not the box's, by the new steps button", () => {
    const { panel, size, scrolled, steps } = openInPanel("running", undefined, 300);
    // The button is 37 px tall: what holds it or comes after it ends that much lower while it shows.
    boxLayout(panel, (element) => {
      const button = [...panel.querySelectorAll("button")].find((one) => one.textContent?.includes("1 new step"));
      return button && (element.contains(button) || button.compareDocumentPosition(element) & Node.DOCUMENT_POSITION_FOLLOWING) ? 263 : 300;
    });
    scrolled(100);
    size.scrollHeight = 1200;
    steps(2);
    fireEvent.click(screen.getByRole("button", { name: /1 new step/ }));
    expect(panel.scrollTop).toBe(500);
  });

  it("is still followed at the top of a box whose transcript is shorter than what it shows", () => {
    const { panel, size, scrolled, steps } = openInPanel("running", undefined, 900);
    scrolled(0);
    size.scrollHeight = 1600;
    steps(2);
    expect(panel.scrollTop).toBe(300);
  });
});
