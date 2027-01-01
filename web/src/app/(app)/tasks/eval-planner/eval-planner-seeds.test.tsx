import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import type { EvalPlan } from "@/data/eval-planner-client";

import { EvalPlannerSeeds } from "./eval-planner-seeds";

afterEach(cleanup);

/** A stored draft. Unnamed keys ride along, as the client schema keeps them. */
function plan(over: Record<string, unknown> = {}): EvalPlan {
  return { id: "plan1", name: "Checkout", ...over };
}

/** One collector row matching `build_seed_plan`'s collector dict. */
function collector(over: Record<string, unknown> = {}) {
  return {
    node_id: "col-linear",
    label: "Linear grabber",
    target_label: "Linear",
    timing: "pre_run_or_daily",
    status: "needs_script",
    artifacts: ["linear-seed.json"],
    sanitization: "redact tokens",
    fact_finding: {
      files: ["trace-to-skill/src/linear.py:12"],
      env_vars: ["LINEAR_API_KEY"],
      questions: ["Where does Linear state get written?"],
    },
    ...over,
  };
}

it("says the plan has no seed record", () => {
  render(<EvalPlannerSeeds plan={plan()} />);
  expect(screen.getByText("No seed plan on this draft.")).toBeInTheDocument();
});

it("shows the schedule, collector counts and a warning", () => {
  render(
    <EvalPlannerSeeds
      plan={plan({
        seed_plan: {
          recommended_schedule: "run_start_or_daily_capture",
          counts: { collectors_total: 2, collectors_ready: 1, collectors_missing: 1 },
          warnings: ["Missing seamless state harvester(s): Linear grabber."],
          collectors: [collector()],
        },
      })}
    />,
  );
  expect(screen.getByText("run_start_or_daily_capture")).toBeInTheDocument();
  expect(screen.getByText("2 / 1 ready / 1 missing")).toBeInTheDocument();
  expect(screen.getByText("Missing seamless state harvester(s): Linear grabber.")).toBeInTheDocument();
});

it("renders a collector as inert text", () => {
  render(
    <EvalPlannerSeeds plan={plan({ seed_plan: { collectors: [collector()] } })} />,
  );
  expect(screen.getByText("Linear")).toBeInTheDocument();
  expect(screen.getByText("pre_run_or_daily")).toBeInTheDocument();
  expect(screen.getByText("needs_script")).toBeInTheDocument();
  expect(screen.getByText("linear-seed.json")).toBeInTheDocument();
  expect(screen.getByText("redact tokens")).toBeInTheDocument();
  expect(screen.getByText("trace-to-skill/src/linear.py:12")).toBeInTheDocument();
  expect(screen.getByText("LINEAR_API_KEY")).toBeInTheDocument();
  expect(screen.getByText("Where does Linear state get written?")).toBeInTheDocument();
  expect(screen.queryByRole("link")).toBeNull();
});

it("keeps a component with no collector", () => {
  render(
    <EvalPlannerSeeds
      plan={plan({
        seed_plan: {
          extractor_checklist: [
            {
              collector_id: null,
              target_label: "Postgres",
              timing: "pre_run_or_daily",
              status: "needs_script",
              grab_step: "Fact-find & capture Postgres state",
              extract_step: "Import into State Pack",
              fact_finding: { files: [], env_vars: ["DATABASE_URL"], questions: [] },
            },
          ],
        },
      })}
    />,
  );
  expect(screen.getByText("Postgres")).toBeInTheDocument();
  expect(screen.getByText("Fact-find & capture Postgres state")).toBeInTheDocument();
  expect(screen.getByText("DATABASE_URL")).toBeInTheDocument();
});

it("skips a seed record that is not an object", () => {
  render(<EvalPlannerSeeds plan={plan({ seed_plan: "later" })} />);
  expect(screen.getByText("No seed plan on this draft.")).toBeInTheDocument();
});

it("keeps a repeated artifact", () => {
  render(
    <EvalPlannerSeeds
      plan={plan({ seed_plan: { collectors: [collector({ artifacts: ["seed.json", "seed.json"] })] } })}
    />,
  );
  expect(screen.getAllByText("seed.json")).toHaveLength(2);
});

it("opens the seed brief from the button", async () => {
  const onOpenSeedBrief = vi.fn();
  render(<EvalPlannerSeeds plan={plan()} onOpenSeedBrief={onOpenSeedBrief} />);
  await userEvent.click(screen.getByRole("button", { name: "Open seed brief" }));
  expect(onOpenSeedBrief).toHaveBeenCalledOnce();
});

it("renders no button without the callback", () => {
  render(<EvalPlannerSeeds plan={plan()} />);
  expect(screen.queryByRole("button")).toBeNull();
});
