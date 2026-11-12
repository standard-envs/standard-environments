/**
 * The task page's gate panel (ticket 135).
 *
 * Two things are defended. The panel leads with per-check facts and demotes
 * the server's singular outcome to a footnote — "many users will collectively
 * run a task with many models, a singular gate outcome doesn't fit the
 * platform model" (principal, 2026-08-26). And the first-run button is offered
 * only while something has never run, because a clean prior result makes
 * re-running it pointless.
 */

import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import type { GateCheck } from "@/contracts";

import { GatePanel } from "./workbench";

const FRESH: GateCheck[] = [
  { id: "schema", label: "schema valid", kind: "check", status: "pass" },
  {
    id: "canary",
    label: "canary absent",
    kind: "info",
    status: "not_run",
    detail: "Contamination provenance, not a pass/fail check.",
  },
  { id: "nop", label: "nop 0.0", kind: "check", status: "not_run", offerable: true },
  {
    id: "oracle",
    label: "oracle 1.0",
    kind: "check",
    status: "not_run",
    offerable: true,
  },
  { id: "check", label: "check · harbor analyze", kind: "check", status: "not_run" },
];

const PASSED: GateCheck[] = [
  { id: "schema", label: "schema valid", kind: "check", status: "pass" },
  { id: "canary", label: "canary present", kind: "info", status: "pass" },
  { id: "nop", label: "nop 0.0", kind: "check", status: "pass" },
  { id: "oracle", label: "oracle 1.0", kind: "check", status: "pass" },
  { id: "check", label: "check · harbor analyze", kind: "check", status: "pass" },
];

describe("GatePanel", () => {
  it("shows every fact with its own state", () => {
    render(
      <GatePanel
        checks={FRESH}
        outcome="not_run"
        canRun={false}
        runError={null}
      />,
    );

    for (const check of FRESH) {
      expect(screen.getByText(check.label)).toBeInTheDocument();
    }
    // Canary is drawn, but it is information rather than a verdict.
    expect(screen.getByText("canary absent")).toHaveAttribute(
      "data-status",
      "not_run",
    );
  });

  it("demotes the singular outcome to a footnote", () => {
    render(
      <GatePanel checks={PASSED} outcome="passing" canRun={false} runError={null} />,
    );
    // Present, and named as the server's derived reading rather than as the
    // headline the panel leads with.
    expect(screen.getByText("server outcome: passing")).toBeInTheDocument();
  });

  it("shows an unknown outcome verbatim rather than hiding it", () => {
    render(
      <GatePanel
        checks={PASSED}
        outcome="some_new_reading"
        canRun={false}
        runError={null}
      />,
    );
    expect(
      screen.getByText("server outcome: some_new_reading"),
    ).toBeInTheDocument();
  });

  it("offers the first run, naming the rungs it would queue", async () => {
    const runGate = vi.fn().mockResolvedValue(undefined);
    const user = userEvent.setup();
    render(
      <GatePanel
        checks={FRESH}
        outcome="not_run"
        canRun
        onRunGate={runGate}
        runError={null}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Run nop → oracle" }));
    expect(runGate).toHaveBeenCalledTimes(1);
    expect(
      await screen.findByRole("button", { name: "Gate queued…" }),
    ).toBeDisabled();
  });

  it("gives way to the recorded results once nothing is offerable", () => {
    render(
      <GatePanel checks={PASSED} outcome="passing" canRun={false} runError={null} />,
    );
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("opens the retained analyze report from the completed check rung", async () => {
    const user = userEvent.setup();
    const checks: GateCheck[] = PASSED.map((check) =>
      check.id === "check"
        ? {
            ...check,
            trialId: "11111111-1111-4111-8111-111111111111",
            report: {
              agent: "claude-code",
              model: "claude-sonnet-4-6",
              criteria: [
                { id: "taskgen_quality", outcome: "pass", explanation: "checked" },
                { id: "security", outcome: "pass", explanation: null },
              ],
            },
          }
        : check,
    );
    render(
      <GatePanel
        checks={checks}
        outcome="passing"
        canRun={false}
        runError={null}
      />,
    );

    await user.click(
      screen.getByRole("button", { name: "View task quality report" }),
    );
    const report = screen.getByRole("dialog", { name: "Task quality report" });
    expect(report).toHaveTextContent("claude-code · claude-sonnet-4-6");
    expect(report).toHaveTextContent("taskgen_quality");
    expect(report).toHaveTextContent("checked");
    expect(report).toHaveTextContent("No explanation retained.");
  });

  it("shows a self-hosted quality-check model by its bare name", async () => {
    const user = userEvent.setup();
    // self_hosted_canonical_model writes self-hosted/<server model id> as the report's model.
    const checks: GateCheck[] = PASSED.map((check) =>
      check.id === "check"
        ? { ...check, trialId: "11111111-1111-4111-8111-111111111111",
            report: { agent: "claude-code", model: "self-hosted/unsloth/NVIDIA-Nemotron-3.5-GGUF", criteria: [] } }
        : check,
    );
    render(<GatePanel checks={checks} outcome="passing" canRun={false} runError={null} />);
    const open = screen.getByRole("button", { name: "View task quality report" });
    expect(open).toHaveAttribute("title", "0 criteria · claude-code · NVIDIA-Nemotron-3.5-GGUF");
    await user.click(open);
    expect(screen.getByRole("dialog", { name: "Task quality report" })).toHaveTextContent("claude-code · NVIDIA-Nemotron-3.5-GGUF");
  });

  it("keeps a refusal next to the control that caused it", async () => {
    const user = userEvent.setup();
    render(
      <GatePanel
        checks={FRESH}
        outcome="not_run"
        canRun
        onRunGate={vi.fn().mockRejectedValue(new Error("no credential"))}
        runError={null}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Run nop → oracle" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("no credential");
    // Re-offerable: a refused queue attempt is not a run.
    expect(
      screen.getByRole("button", { name: "Run nop → oracle" }),
    ).toBeEnabled();
  });
});
