import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import type { CriteriaSet } from "@/contracts";
import type { ModuleCapabilities } from "../types";

import { criteriaListConfigSchema } from "./manifest";
import CriteriaList from "./module";

const CAPS: ModuleCapabilities = { canWrite: true, canReview: false, isAdmin: false, isOwner: false };
const criteria: CriteriaSet = {
  aggregation: "weighted_mean",
  criteria: [
    {
      id: "ledger",
      statement: "The ledger is reconciled",
      kind: "judge",
      weight: 1,
      path: "tests/ledger/rubric.toml",
      dimension: "ledger",
      fn: "judge",
      config: {
        files: ["/app/output.json"],
        bounds: { min: 0, max: 1 },
      },
    },
  ],
};

describe("CriteriaList", () => {
  it("does not present placeholder weights as native scoring policy", () => {
    render(<CriteriaList instanceId="native" config={criteriaListConfigSchema.parse({ defaultExpanded: true, groupByDimension: true })}
      data={{ criteria: { ...criteria, aggregation: "reported" } }}
      actions={{ "criteria.setWeight": vi.fn(), "criteria.setStatement": vi.fn(), "criteria.remove": vi.fn(), "ui.openCriterion": vi.fn() }} capabilities={CAPS} />);
    expect(screen.getByText(/verifier-defined scoring/)).toBeVisible();
    expect(screen.queryByRole("spinbutton")).toBeNull();
    expect(document.body).not.toHaveTextContent(/weight|1w|w 1/i);
  });

  it("does not infer invalid grading from an absent structured rubric", () => {
    render(<CriteriaList instanceId="criteria" config={criteriaListConfigSchema.parse({})}
      data={{ criteria: { aggregation: "weighted_mean", criteria: [] } }}
      actions={{ "criteria.setWeight": vi.fn(), "criteria.setStatement": vi.fn(), "criteria.remove": vi.fn(), "ui.openCriterion": vi.fn() }}
      capabilities={CAPS} />);
    expect(screen.getByText(/No structured criteria are recorded/)).toBeVisible();
    expect(screen.queryByText(/cannot clear the validity gate/)).toBeNull();
  });

  it("renders nested RewardKit configuration as JSON instead of object coercion", () => {
    render(
      <CriteriaList
        instanceId="criteria"
        config={criteriaListConfigSchema.parse({ defaultExpanded: true })}
        data={{ criteria }}
        actions={{
          "criteria.setWeight": vi.fn(async () => {}),
          "criteria.setStatement": vi.fn(async () => {}),
          "criteria.remove": vi.fn(async () => {}),
          "ui.openCriterion": vi.fn(),
        }}
        capabilities={CAPS}
      />,
    );

    expect(screen.getByText('["/app/output.json"]')).toBeInTheDocument();
    expect(screen.getByText('{"min":0,"max":1}')).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent("[object Object]");
  });

  it("gives two steps that reuse one criterion id their own rows", () => {
    const [base] = criteria.criteria;
    const step = (name: string) => ({
      ...base,
      id: "g01",
      path: `steps/${name}/tests/recall/judge.toml`,
      dimension: `${name}/recall`,
    });
    render(
      <CriteriaList
        instanceId="criteria"
        config={criteriaListConfigSchema.parse({ defaultExpanded: true })}
        data={{ criteria: { aggregation: "weighted_mean", criteria: [step("review"), step("validator")] } }}
        actions={{
          "criteria.setWeight": vi.fn(async () => {}),
          "criteria.setStatement": vi.fn(async () => {}),
          "criteria.remove": vi.fn(async () => {}),
          "ui.openCriterion": vi.fn(),
        }}
        capabilities={CAPS}
      />,
    );

    const bodies = [...document.querySelectorAll('[id$="-body"]')].map((body) => body.id);
    expect(bodies).toEqual(["criteria-review/g01-body", "criteria-validator/g01-body"]);
  });

  it("commits an edited criterion statement through the module action", async () => {
    const user = userEvent.setup();
    const setStatement = vi.fn(async () => {});
    render(
      <CriteriaList
        instanceId="criteria"
        config={criteriaListConfigSchema.parse({ defaultExpanded: true })}
        data={{ criteria }}
        actions={{
          "criteria.setWeight": vi.fn(async () => {}),
          "criteria.setStatement": setStatement,
          "criteria.remove": vi.fn(async () => {}),
          "ui.openCriterion": vi.fn(),
        }}
        capabilities={CAPS}
      />,
    );

    const statement = screen.getByLabelText("criterion statement ledger");
    await user.clear(statement);
    await user.type(statement, "The reconciled ledger balances");
    await user.tab();

    expect(setStatement).toHaveBeenCalledWith(
      "ledger",
      "The reconciled ledger balances",
    );
  });

  it("commits one weight change on blur instead of one revision per keystroke", async () => {
    const user = userEvent.setup();
    const setWeight = vi.fn(async () => {});
    render(
      <CriteriaList
        instanceId="criteria"
        config={criteriaListConfigSchema.parse({ defaultExpanded: true })}
        data={{ criteria }}
        actions={{
          "criteria.setWeight": setWeight,
          "criteria.setStatement": vi.fn(async () => {}),
          "criteria.remove": vi.fn(async () => {}),
          "ui.openCriterion": vi.fn(),
        }}
        capabilities={CAPS}
      />,
    );

    const weight = screen.getByRole("spinbutton", { name: "weight" });
    await user.clear(weight);
    await user.type(weight, "3");
    expect(setWeight).not.toHaveBeenCalled();
    await user.tab();

    expect(setWeight).toHaveBeenCalledTimes(1);
    expect(setWeight).toHaveBeenCalledWith("ledger", 3);
  });

  it("rolls back and reports a rejected criterion save", async () => {
    const user = userEvent.setup();
    const setStatement = vi.fn(async () => {
      throw new Error("Draft changed in another tab");
    });
    render(
      <CriteriaList
        instanceId="criteria"
        config={criteriaListConfigSchema.parse({ defaultExpanded: true })}
        data={{ criteria }}
        actions={{
          "criteria.setWeight": vi.fn(async () => {}),
          "criteria.setStatement": setStatement,
          "criteria.remove": vi.fn(async () => {}),
          "ui.openCriterion": vi.fn(),
        }}
        capabilities={CAPS}
      />,
    );

    const statement = screen.getByLabelText("criterion statement ledger");
    await user.clear(statement);
    await user.type(statement, "A value that was not persisted");
    await user.tab();

    await waitFor(() => expect(statement).toHaveValue(criteria.criteria[0]?.statement));
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Draft changed in another tab",
    );
  });
});

it("shows an unstructured source rubric instead of an empty criteria message", () => {
  render(<CriteriaList instanceId="source" config={criteriaListConfigSchema.parse({})}
    data={{ criteria: { aggregation: "reported", criteria: [], rubricDocuments: [{ path: "tests/rubric.md", content: "# Quality\nExplain the calculation." }] } }}
    actions={{ "criteria.setWeight": vi.fn(), "criteria.setStatement": vi.fn(), "criteria.remove": vi.fn(), "ui.openCriterion": vi.fn() }} capabilities={CAPS} />);
  expect(screen.getByText("Explain the calculation.")).toBeVisible();
  expect(screen.queryByText(/No structured criteria/)).toBeNull();
});

it("keeps native criteria read-only for a writer", () => {
  render(<CriteriaList instanceId="native" config={criteriaListConfigSchema.parse({ defaultExpanded: true })}
    data={{ criteria: { ...criteria, criteria: criteria.criteria.map((item) => ({ ...item, editable: false })) } }}
    actions={{ "criteria.setWeight": vi.fn(), "criteria.setStatement": vi.fn(), "criteria.remove": vi.fn(), "ui.openCriterion": vi.fn() }} capabilities={CAPS} />);
  expect(screen.queryByRole("button", { name: "remove" })).toBeNull();
  expect(screen.getByRole("spinbutton")).toBeDisabled();
});

it("keeps supported weights editable beside a read-only rubric", () => {
  /** Keep the supported input usable without exposing read-only weights or totals. */
  const supported = { ...criteria.criteria[0], editable: true };
  const advanced = { ...supported, id: "advanced", editable: false, weight: -1 };
  render(<CriteriaList instanceId="mixed" config={criteriaListConfigSchema.parse({ defaultExpanded: true })}
    data={{ criteria: { aggregation: "reported", criteria: [supported, advanced] } }}
    actions={{ "criteria.setWeight": vi.fn(), "criteria.setStatement": vi.fn(), "criteria.remove": vi.fn(), "ui.openCriterion": vi.fn() }} capabilities={CAPS} />);
  expect(screen.getAllByRole("spinbutton", { name: "weight" })).toHaveLength(1);
  expect(screen.getByRole("spinbutton", { name: "weight" })).toBeEnabled();
  expect(screen.getByRole("spinbutton", { name: "weight" })).toHaveValue(1);
  expect(screen.queryByText("w -1")).toBeNull();
  expect(screen.queryByText(/0 weight|0w/)).toBeNull();
});

it("distinguishes both judge sources and suppresses ambiguous id-only actions", () => {
  const rows = ["first", "second"].map((name) => ({
    ...criteria.criteria[0], statement: name, editable: false,
    path: `steps/review/tests/ledger/${name} file.toml`,
  }));
  render(<CriteriaList instanceId="sources"
    config={criteriaListConfigSchema.parse({ defaultExpanded: true, showPaths: false })}
    data={{ criteria: { aggregation: "reported", criteria: rows } }}
    actions={{ "criteria.setWeight": vi.fn(), "criteria.setStatement": vi.fn(), "criteria.remove": vi.fn(), "ui.openCriterion": vi.fn() }}
    capabilities={CAPS} />);
  const buttons = screen.getAllByRole("button", { expanded: true });
  const controls = buttons.map((button) => button.getAttribute("aria-controls")!);
  expect(new Set(controls).size).toBe(2);
  for (const [index, control] of controls.entries()) {
    expect(control).not.toMatch(/\s/);
    expect(buttons[index]).toHaveTextContent(rows[index].path);
    expect(document.getElementById(control)).toHaveTextContent(rows[index].path);
  }
  expect(screen.queryByRole("button", { name: /open|remove/ })).toBeNull();
  expect(screen.queryByRole("textbox")).toBeNull();
});

it("checks id-only actions against the whole rubric before filtering by kind", () => {
  const [base] = criteria.criteria;
  render(<CriteriaList instanceId="filtered" config={criteriaListConfigSchema.parse({ defaultExpanded: true, kinds: ["judge"] })}
    data={{ criteria: { ...criteria, criteria: [base, {
      ...base, kind: "programmatic", path: "steps/other/tests/check.py", dimension: "other/reward",
    }] } }}
    actions={{ "criteria.setWeight": vi.fn(), "criteria.setStatement": vi.fn(), "criteria.remove": vi.fn(), "ui.openCriterion": vi.fn() }}
    capabilities={CAPS} />);
  expect(screen.getByText(base.statement)).toBeVisible();
  expect(screen.queryByRole("button", { name: /open|remove/ })).toBeNull();
  expect(screen.queryByRole("textbox")).toBeNull();
});
