import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import type { ExecutionMetrics } from "@/data/observability";
import { Bars, Distribution, Scatter, XY } from "./observability-charts";

afterEach(cleanup);

const label = "Model · Harness version · high reasoning";

/** Read-only rows retain full-label keyboard access without claiming a button action. */
it("keeps static bars out of button navigation while retaining keyboard access to full labels", async () => {
  const user = userEvent.setup();
  render(<><Bars rows={[{ label, value: 2 }]} /><button>Next control</button></>);

  const row = screen.getByRole("group", { name: `${label} 2` });
  expect(within(row).queryByRole("button")).not.toBeInTheDocument();
  expect(row).not.toHaveAttribute("tabindex");
  await user.tab();
  const tooltip = within(row).getByRole("tooltip");
  expect(document.activeElement).toHaveAttribute("aria-describedby", tooltip.id);
  expect(tooltip).toHaveTextContent(label);
  expect(tooltip).toHaveClass("group-focus-within:block");
  await user.tab();
  expect(screen.getByRole("button", { name: "Next control" })).toHaveFocus();
});

/** One focus stop must support both native activation keys and the full label. */
it("keeps selectable bars as a single keyboard stop with working Enter and Space actions", async () => {
  const user = userEvent.setup();
  const onSelect = vi.fn();
  render(<><Bars rows={[{ label, value: 2 }]} onSelect={onSelect} /><button>Next control</button></>);

  const row = screen.getByRole("button", { name: `${label} 2` });
  expect(row.querySelector("[tabindex]")).not.toBeInTheDocument();
  await user.tab();
  expect(row).toHaveFocus();
  expect(row).toHaveClass("group");
  expect(within(row).getByRole("tooltip")).toHaveClass("group-focus-within:block");
  expect(within(row).getByRole("tooltip")).toHaveTextContent(label);
  await user.keyboard("{Enter}");
  await user.keyboard(" ");
  expect(onSelect).toHaveBeenCalledTimes(2);
  expect(onSelect).toHaveBeenNthCalledWith(1, label);
  expect(onSelect).toHaveBeenNthCalledWith(2, label);
  await user.tab();
  expect(screen.getByRole("button", { name: "Next control" })).toHaveFocus();
});


/** Chart containers must leave their labels and trial links in the accessibility tree. */
it("exposes distribution labels and evidence links outside an image role", async () => {
  const user = userEvent.setup();
  const execution: ExecutionMetrics = {
    execution_id: "trial-one", trial_id: "trial-one", task_id: "task", task_name: "org/task", capability: null,
    configuration: {}, harness: "codex", model: "model", outcome: "scored", reward: 1,
    metrics: {}, tools: {}, findings: {}, criteria: [], trace_status: "unavailable",
  };
  render(<Distribution groups={[{ label, executions: [execution] }]} value={() => 2} label="Cost" />);
  const chart = screen.getByRole("group", { name: "Cost distribution" });
  expect(chart).not.toHaveAttribute("role", "img");
  await user.tab();
  expect(document.activeElement).toHaveAttribute("aria-describedby", within(chart).getByRole("tooltip").id);
  expect(within(chart).getByRole("link", { name: "org/task: 2" })).toHaveAttribute("href", "/trials/trial-one");
});

it("draws an uncolored distribution's box, median and points neutral, keeping blue for links", () => {
  const execution: ExecutionMetrics = {
    execution_id: "trial-one", trial_id: "trial-one", task_id: "task", task_name: "org/task", capability: null,
    configuration: {}, harness: "codex", model: "model", outcome: "scored", reward: 1,
    metrics: {}, tools: {}, findings: {}, criteria: [], trace_status: "unavailable",
  };
  render(<Distribution groups={[{ label, executions: [execution] }]} value={() => 2} label="Cost" />);
  const chart = screen.getByRole("group", { name: "Cost distribution" });
  const marks = [...chart.querySelectorAll("rect, circle")].map((m) => m.getAttribute("fill"));
  expect(marks.length).toBeGreaterThan(1);
  for (const fill of marks) expect(fill).not.toBe("var(--accent)");
});

it("pins a label's full-text tooltip to the viewport, so a scrolling panel cannot clip it", async () => {
  render(<Bars rows={[{ label, value: 1 }]} />);
  const user = userEvent.setup();
  await user.hover(screen.getByText("Model"));
  const tooltip = screen.getByRole("tooltip");
  expect(tooltip).toHaveClass("fixed");
  expect(tooltip).toHaveStyle({ left: "0px", top: "-8px" });
});

it("moves a shown tooltip with its label when a panel scrolls", async () => {
  render(<Bars rows={[{ label, value: 1 }]} />);
  const user = userEvent.setup();
  const name = screen.getByText("Model");
  await user.hover(name);
  vi.spyOn(name.parentElement!, "getBoundingClientRect").mockReturnValue({ left: 12, top: 140 } as DOMRect);
  fireEvent.scroll(window);
  expect(screen.getByRole("tooltip")).toHaveStyle({ left: "12px", top: "132px" });
});

/** The last bottom-axis label ends at the plot edge rather than overflowing the chart. */
it("anchors each scatter chart's right-most x label at its end so it stays inside the plot", () => {
  const execution: ExecutionMetrics = {
    execution_id: "trial-one", trial_id: "trial-one", task_id: "task", task_name: "org/task", capability: null,
    configuration: {}, harness: "codex", model: "model", outcome: "scored", reward: 1,
    metrics: {}, tools: {}, findings: {}, criteria: [], trace_status: "unavailable",
  };
  render(<><Scatter rows={[execution]} x={() => 0.2345} label="Reported cost ($)" money /><XY groups={[{ label, executions: [execution] }]} x={() => 3} y={() => 4} xLabel="Tokens" yLabel="Turns" /></>);
  for (const name of ["Score versus Reported cost ($)", "Turns versus Tokens"]) {
    const ticks = [...screen.getByRole("img", { name }).querySelectorAll('text[y="219"]')];
    expect(ticks.at(-1)).toHaveAttribute("text-anchor", "end");
    expect(ticks[0]).toHaveAttribute("text-anchor", "middle");
  }
});

/** Left-axis labels fit inside the chart's view box at their 15px size. */
it("leaves each scatter chart room on the left for its widest 15px y label", () => {
  const execution: ExecutionMetrics = {
    execution_id: "trial-one", trial_id: "trial-one", task_id: "task", task_name: "org/task", capability: null,
    configuration: {}, harness: "codex", model: "model", outcome: "scored", reward: -0.25,
    metrics: {}, tools: {}, findings: {}, criteria: [], trace_status: "unavailable",
  };
  render(<><Scatter rows={[execution, { ...execution, execution_id: "two", reward: 1 }]} x={() => 3} label="Total tokens" /><XY groups={[{ label, executions: [execution] }]} x={() => 3} y={() => 12500} xLabel="Tokens" yLabel="Turns" /></>);
  for (const name of ["Score versus Total tokens", "Turns versus Tokens"]) {
    const svg = screen.getByRole("img", { name });
    const minX = Number(svg.getAttribute("viewBox")!.split(" ")[0]);
    for (const tick of svg.querySelectorAll('text[text-anchor="end"]:not([y="219"])')) {
      // A 15px sans label is at most about 0.6em per character wide.
      expect(Number(tick.getAttribute("x")) - minX).toBeGreaterThanOrEqual(tick.textContent!.length * 15 * 0.6);
    }
  }
});
