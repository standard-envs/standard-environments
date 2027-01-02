import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import type { EvalPlan } from "@/data/eval-planner-client";
import * as plannerClient from "@/data/eval-planner-client";

import { EvalPlannerSeeds } from "./eval-planner-seeds";

afterEach(cleanup);
afterEach(vi.restoreAllMocks);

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

it.each([
  { collectors_total: 1, collectors_missing: 0 },
  { collectors_total: 1, collectors_ready: 1, collectors_missing: Infinity },
])("shows available policy counts and omits incomplete collector totals (%o)", (counts) => {
  render(
    <EvalPlannerSeeds
      plan={plan({
        seed_plan: {
          counts: { ...counts, stateless: 0, har_recorded_seed: NaN },
          collectors: [collector()],
        },
      })}
    />,
  );
  expect(screen.getByText("Linear")).toBeInTheDocument();
  expect(screen.queryByText("Collectors")).not.toBeInTheDocument();
  const policies = within(screen.getByLabelText("Capture policies"));
  expect(policies.getAllByRole("article")).toHaveLength(1);
  expect(policies.getByText("Stateless")).toBeInTheDocument();
  expect(policies.getByText("0")).toBeInTheDocument();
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
  expect(screen.getByRole("link", { name: "Open State Packs" })).toHaveAttribute("href", "/tasks?section=eval-library&view=artifacts&artifactSection=state-packs");
});

it("keeps checklist rows with no matching collector", () => {
  render(
    <EvalPlannerSeeds
      plan={plan({
        seed_plan: {
          collectors: [collector()],
          extractor_checklist: [
            {
              collector_id: null,
              target_node_id: "postgres",
              target_label: "Postgres",
              timing: "pre_run_or_daily",
              status: "needs_script",
              grab_step: "Fact-find & capture Postgres state",
              extract_step: "Import into State Pack",
              fact_finding: { files: [], env_vars: ["DATABASE_URL"], questions: [] },
            },
            { collector_id: "removed-grabber", target_node_id: "redis", target_label: "Redis" },
            { collector_id: "col-linear", target_node_id: "linear", target_label: "Linear" },
          ],
        },
      })}
    />,
  );
  const grabbers = within(screen.getByRole("list", { name: "Grabbers" }));
  expect(grabbers.getByText("Postgres")).toBeInTheDocument();
  expect(grabbers.getByText("Fact-find & capture Postgres state")).toBeInTheDocument();
  expect(grabbers.getByText("DATABASE_URL")).toBeInTheDocument();
  expect(grabbers.getByText("Redis")).toBeInTheDocument();
  expect(grabbers.getAllByText("Linear")).toHaveLength(1);
});

it("renders every grabber without key collisions when stored identifiers repeat", () => {
  const consoleError = vi.spyOn(console, "error");
  render(
    <EvalPlannerSeeds
      plan={plan({
        seed_plan: {
          collectors: [
            collector({ node_id: "1", target_label: "Linear" }),
            collector({ node_id: "", target_label: "GitHub" }),
            collector({ node_id: "1", target_label: "Slack" }),
          ],
          extractor_checklist: [
            { collector_id: null, target_node_id: "1", target_label: "Postgres" },
            { collector_id: null, target_label: "Redis" },
            { collector_id: null, target_node_id: "1", target_label: "SQLite" },
          ],
        },
      })}
    />,
  );
  const grabbers = within(screen.getByRole("list", { name: "Grabbers" }));
  for (const target of ["Linear", "GitHub", "Slack", "Postgres", "Redis", "SQLite"]) {
    expect(grabbers.getByText(target)).toBeInTheDocument();
  }
  const keyWarnings = consoleError.mock.calls.filter(([message]) => String(message).includes("same key"));
  expect(keyWarnings).toEqual([]);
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

it("records a checklist tick against the draft version", async () => {
  const draft = plan({ checks: [{ id: "grab:db", status: "pending" }], seed_plan: {
    extractor_checklist: [{ target_node_id: "db", target_label: "Database", grab_check_id: "grab:db", extract_check_id: "extract:db", grab_step: "Capture database", extract_step: "Sanitize database" }],
  } });
  const record = vi.spyOn(plannerClient, "recordEvalPlanCheck").mockResolvedValue({ format: 1, version: 4, plan: draft });
  const writes = { pending: new Map(), claim: vi.fn(() => true), release: vi.fn(), install: vi.fn(), refresh: vi.fn(), active: { current: true } };
  render(<EvalPlannerSeeds plan={draft} planVersion={3} writes={writes} />);
  await userEvent.click(screen.getByRole("checkbox", { name: /capture database/i }));
  expect(record).toHaveBeenCalledWith("plan1", expect.objectContaining({ id: "grab:db", status: "verified", expected_version: 3 }));
  expect(writes.install).toHaveBeenCalled();
});

it("keeps checks read-only without write context", () => {
  const record = vi.spyOn(plannerClient, "recordEvalPlanCheck");
  render(<EvalPlannerSeeds plan={plan({ checks: [{ id: "grab:db", status: "verified" }], seed_plan: {
    extractor_checklist: [{ target_label: "Database", grab_check_id: "grab:db", extract_check_id: "grab:db", grab_step: "Capture database" }],
  } })} />);
  expect(screen.getByRole("checkbox", { name: /capture database/i })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: /capture database/i })).toBeDisabled();
  expect(screen.getAllByRole("checkbox")).toHaveLength(1);
  expect(record).not.toHaveBeenCalled();
});

it("retries an uncertain check with the original request", async () => {
  const draft = plan({ seed_plan: { extractor_checklist: [{ target_label: "Database", grab_check_id: "grab:db", extract_check_id: "grab:db", grab_step: "Capture database" }] } });
  const record = vi.spyOn(plannerClient, "recordEvalPlanCheck").mockRejectedValueOnce(new TypeError("network")).mockResolvedValueOnce({ format: 1, version: 4, plan: draft });
  const writes = { pending: new Map(), claim: vi.fn(() => true), release: vi.fn(), install: vi.fn(), refresh: vi.fn(), active: { current: true } };
  render(<EvalPlannerSeeds plan={draft} planVersion={3} writes={writes} />);
  await userEvent.click(screen.getByRole("checkbox", { name: /capture database/i }));
  await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
  await waitFor(() => expect(record).toHaveBeenCalledTimes(2));
  expect(record.mock.calls[1]).toEqual(record.mock.calls[0]);
  expect(writes.refresh).toHaveBeenCalledWith("plan1");
  expect(writes.install).toHaveBeenCalled();
});

it("holds check changes after a version conflict until reload succeeds", async () => {
  const draft = plan({ seed_plan: { extractor_checklist: [{ target_label: "Database", grab_check_id: "g", extract_check_id: "g", grab_step: "Capture database" }] } });
  vi.spyOn(plannerClient, "recordEvalPlanCheck").mockRejectedValueOnce(new plannerClient.EvalPlannerConflictError({ error: "newer_version", summary: "changed", version: 4 }));
  const writes = { pending: new Map(), claim: vi.fn(() => true), release: vi.fn(), install: vi.fn(), refresh: vi.fn(), active: { current: true } };
  const reread = vi.fn().mockResolvedValueOnce({ format: 1, plan: draft, version: 3 }).mockResolvedValueOnce({ format: 1, plan: draft, version: 4 });
  render(<EvalPlannerSeeds plan={draft} planVersion={3} writes={writes} reread={reread} />);
  await userEvent.click(screen.getByRole("checkbox", { name: /capture database/i }));
  expect(await screen.findByRole("checkbox", { name: /capture database/i })).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Reload latest" }));
  expect(screen.getByRole("checkbox", { name: /capture database/i })).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Reload latest" }));
  await waitFor(() => expect(screen.getByRole("checkbox", { name: /capture database/i })).toBeEnabled());
  expect(reread).toHaveBeenCalledWith("plan1");
});

it("shows seed/reset details and offers generation for uncovered targets", async () => {
  const one = vi.fn();
  const all = vi.fn();
  render(<EvalPlannerSeeds onGenerateGrabber={one} onGenerateAllGrabbers={all} plan={plan({ seed_plan: {
    collectors: [collector({ detected_scripts: ["sync.py"], command_hint: "python sync.py", state_pack_paths: ["packs/linear.json"] })],
    extractor_checklist: [{ target_node_id: "db", target_label: "Database", grab_check_id: "g", extract_check_id: "e" }],
    items: [{ node_id: "db", label: "Database", stateful: true, capture_policy: "snapshot_or_migrations", artifacts: ["db.sql"], connector: "postgres", capture_strategy: "dump", reset_rule: "restore", couplings: ["queue"] }],
  } })} />);
  for (const value of ["sync.py", "python sync.py", "packs/linear.json", "db.sql", "postgres", "dump", "restore", "queue"]) expect(screen.getByText(value)).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Generate state card" }));
  await userEvent.click(screen.getByRole("button", { name: "Generate missing grabber cards" }));
  expect(one).toHaveBeenCalledWith("db");
  expect(all).toHaveBeenCalledOnce();
});
