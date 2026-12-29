import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { TaskSearchResultCard } from "./TaskSearchResultCard";
import type { TaskSearchHitView } from "./types";

const baseHit: TaskSearchHitView = {
  task_id: "11111111-2222-3333-4444-555555555555",
  digest: "abcdef1234567890",
  score: 14.5,
  reason: { kind: "task", fields: ["mcps_text", "apps"] },
  runtime: { runs: 12, median_seconds: 85, p90_seconds: 140, timing: "agent" },
  title: "Post weekly incident summary to Slack",
  name: "slack-incident-summary",
  benchmark_id: "bench-1",
  benchmark_name: "Enterprise Ops Bench",
  apps: ["slack", "linear"],
  mcps: ["slack-mcp"],
  declared_difficulty: "hard",
  empirical_metrics: {
    source: "blended",
    model_count: 6,
    mean_score: 0.725,
    difficulty_band: "medium",
    typical_runtime_sec: 42,
  },
};

describe("TaskSearchResultCard", () => {
  it("renders declared and empirical difficulty separately with empirical runtime precedence", () => {
    render(<TaskSearchResultCard hit={baseHit} benchmarkHref="/benchmarks/bench-1" />);

    expect(screen.getByRole("heading", { name: "Post weekly incident summary to Slack" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Enterprise Ops Bench" })).toHaveAttribute(
      "href",
      "/benchmarks/bench-1",
    );
    expect(screen.getByText("Task match")).toBeInTheDocument();
    expect(screen.getByText("Named MCP, App")).toBeInTheDocument();
    expect(screen.getByText("slack")).toBeInTheDocument();
    expect(screen.getByText("linear")).toBeInTheDocument();
    expect(screen.getByText("slack-mcp")).toBeInTheDocument();

    expect(screen.getByText("Declared: hard")).toBeInTheDocument();
    expect(screen.getByText("Empirical: medium")).toBeInTheDocument();
    expect(screen.getByText("6 models · 72.5%")).toBeInTheDocument();

    // Empirical typical_runtime_sec (42s) wins over runtime.median_seconds (85s).
    expect(screen.getByText("Runtime 42.0s")).toBeInTheDocument();
    expect(screen.queryByText(/1:25/)).not.toBeInTheDocument();
  });

  it("handles declared-only, empirical-only, and unknown difficulty/runtime states cleanly", () => {
    const { rerender } = render(
      <TaskSearchResultCard
        hit={{ ...baseHit, empirical_metrics: null, runtime: { median_seconds: 95 } }}
      />,
    );
    expect(screen.getByText("Declared: hard")).toBeInTheDocument();
    expect(screen.queryByText(/Empirical:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/models/)).not.toBeInTheDocument();
    expect(screen.getByText("Runtime 1:35")).toBeInTheDocument();

    rerender(
      <TaskSearchResultCard
        hit={{
          ...baseHit,
          declared_difficulty: null,
          empirical_metrics: {
            source: "internal_ge",
            model_count: 1,
            mean_score: 0,
            difficulty_band: null,
            typical_runtime_sec: 0,
          },
        }}
      />,
    );
    expect(screen.queryByText(/Declared:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Empirical:/)).not.toBeInTheDocument();
    expect(screen.getByText("1 model · 0%")).toBeInTheDocument();
    expect(screen.getByText("Runtime 0ms")).toBeInTheDocument();

    rerender(
      <TaskSearchResultCard
        hit={{
          ...baseHit,
          declared_difficulty: null,
          empirical_metrics: null,
          runtime: null,
          apps: [],
          mcps: [],
        }}
      />,
    );
    expect(screen.queryByText(/Declared:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Empirical:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Runtime/)).not.toBeInTheDocument();
  });

  it("supports button-based benchmark drill-down and falls back to name/digest", async () => {
    const user = userEvent.setup();
    const onSelectBenchmark = vi.fn();
    render(
      <TaskSearchResultCard
        hit={{ ...baseHit, title: null, name: undefined }}
        onSelectBenchmark={onSelectBenchmark}
      />,
    );

    expect(screen.getByRole("heading", { name: "11111111" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Enterprise Ops Bench" }));
    expect(onSelectBenchmark).toHaveBeenCalledWith("bench-1");
  });
});
