import { ReactFlow } from "@xyflow/react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { EddBoard } from "@/data/edd-client";

import { CANVAS_COLOR_MODE, edgeLabel, nextNodePosition, nodePosition, quickNode, resolveSmartEdge, WIRE_KINDS } from "./edd-canvas-utils";
import { type EddFlowNode, EddNodeCard } from "./edd-node-card";
import type { EddNodeRecord } from "./edd-types";

const NODE_TYPES = { eddNode: EddNodeCard };

/** A stored node as `boardNodes` hands it to the card. */
function record(fields: Record<string, unknown> = {}): EddNodeRecord {
  return {
    id: "agent-1", label: "Checkout Agent", kind: "agent", seed_strategy: "none", seed_spec: "",
    db_source_hint: "", state_pack_id: "", recon_notes: "", ...fields,
  };
}

/** Draw one card on a React Flow surface, sized so jsdom shows it. */
function renderCard(fields: Record<string, unknown> = {}, data: Partial<EddFlowNode["data"]> = {}) {
  const node: EddFlowNode = {
    id: "agent-1", type: "eddNode", position: { x: 0, y: 0 }, initialWidth: 254, initialHeight: 120,
    data: { record: record(fields), busy: false, wireSource: false, ...data },
  };
  render(<ReactFlow nodes={[node]} nodeTypes={NODE_TYPES} />);
  return within(document.querySelector<HTMLElement>(".react-flow__node")!);
}

describe("EDD node card", () => {
  it("shows every chip the stored fields call for", () => {
    const card = renderCard({
      agent_pattern: "react_loop", runtime_mode: "seeded_sandbox", seed_strategy: "state_pack",
      catalog_match: { id: "stripe-twin" }, harness_or_model: "langgraph", repo_name: "example/payments",
      state_pack_id: "pack-9", description: "Handles checkout",
    });
    for (const text of ["Agent", "ReAct / Loop", "Seeded", "State Pack", "fake:stripe-twin", "langgraph", "example/payments", "pack:pack-9", "Handles checkout"]) {
      expect(card.getByText(text)).toBeInTheDocument();
    }
  });

  it("draws a sticky note on light paper with no runtime chip", () => {
    const card = renderCard({ kind: "sticky_note", label: "Open question" });
    expect(card.getByText("Open question").closest(".edd-node")).toHaveAttribute("data-theme", "light");
    expect(card.queryByText("Planned")).not.toBeInTheDocument();
  });

  it("hands Wire and Remove the card's node id", () => {
    const onWire = vi.fn();
    const onDelete = vi.fn();
    const card = renderCard({}, { onWire, onDelete });
    fireEvent.click(card.getByRole("button", { name: "Wire from Checkout Agent" }));
    fireEvent.click(card.getByRole("button", { name: "Remove Checkout Agent from board" }));
    expect(onWire).toHaveBeenCalledExactlyOnceWith("agent-1");
    expect(onDelete).toHaveBeenCalledExactlyOnceWith("agent-1");
  });

  it("disables its actions while busy", () => {
    const card = renderCard({}, { busy: true, onWire: vi.fn(), onDelete: vi.fn() });
    for (const button of card.getAllByRole("button")) expect(button).toBeDisabled();
  });

  it("has no actions for a read-only viewer", () => {
    expect(renderCard().queryAllByRole("button")).toEqual([]);
    expect(screen.getByText("Checkout Agent")).toBeInTheDocument();
  });
});

describe("smart wiring", () => {
  /** A node as the wiring rule reads it, named after its kind. */
  const node = (kind: string) => ({ id: kind, kind });
  const board: EddBoard = {
    id: "b", name: "B", schema_version: 1, architecture: { agent_pattern: "react_loop", framework: "langgraph" },
  };

  it.each([
    ["subagent", "agent", "agent", "subagent", "delegates_to"],
    ["data_store", "persistent_agent", "persistent_agent", "data_store", "reads_writes"],
    ["fake_app", "agent", "agent", "fake_app", "calls_tool"],
    ["template_blueprint", "agent", "agent", "template_blueprint", "reuses_from"],
    ["alert_trigger", "agent", "alert_trigger", "agent", "triggers"],
    ["agent", "delegated_agent", "agent", "delegated_agent", "delegates_to"],
    ["repo_piece", "data_store", "repo_piece", "data_store", "reads_writes"],
    ["agent", "template_blueprint", "agent", "template_blueprint", "reuses_from"],
    ["sticky_note", "agent", "sticky_note", "agent", "annotates"],
    ["agent", "distributed_system", "agent", "distributed_system", "calls_tool"],
  ])("wires %s to %s as %s → %s %s", (from, to, source, target, kind) => {
    expect(resolveSmartEdge(node(from), node(to), "auto")).toEqual({ source, target, kind });
  });

  it("keeps the direction and kind a person chose", () => {
    expect(resolveSmartEdge(node("subagent"), node("agent"), "seeds_into")).toEqual({ source: "subagent", target: "agent", kind: "seeds_into" });
  });

  it("stores the local planner's wording on a new edge", () => {
    expect(["calls_tool", "recons", "delegates_to", "reads_writes"].map(edgeLabel))
      .toEqual(["Calls Tool / API / MCP", "Observes / Monitors", "Delegates to", "Reads / Writes"]);
    expect(WIRE_KINDS).toHaveLength(8);
  });

  it("keeps a stored position and lays other nodes on a three-column grid", () => {
    expect(nodePosition(record({ position: { x: 5, y: 9 } }), 3)).toEqual({ x: 5, y: 9 });
    expect(nodePosition(record({ position: { x: "5" } }), 3)).toEqual({ x: 100, y: 265 });
    expect([0, 2, 3, 7].map(nextNodePosition)).toEqual([{ x: 100, y: 80 }, { x: 700, y: 80 }, { x: 100, y: 265 }, { x: 400, y: 450 }]);
  });

  it("starts each of the seven quick-add kinds with its own defaults", () => {
    const defaults = ["agent", "subagent", "distributed_system", "alert_trigger", "data_store", "repo_piece", "sticky_note"]
      .map((kind) => quickNode(kind, board))
      .map((made) => [made.label, made.runtime_mode, made.seed_strategy]);
    expect(defaults).toEqual([
      ["Target Agent", "planned", "none"], ["Subagent / Worker", "planned", "none"],
      ["System / Service", "seeded_sandbox", "none"], ["Trigger / Event", "seeded_sandbox", "agent_fake_seed"],
      ["Database / Store", "seeded_sandbox", "agent_fake_seed"], ["Repo / Module", "seeded_sandbox", "none"],
      ["Note", "planned", "none"],
    ]);
    expect(quickNode("agent", board)).toMatchObject({ agent_pattern: "react_loop", harness_or_model: "langgraph" });
  });
});

describe("canvas theme", () => {
  it("keeps React Flow's theme class off the surface, so the app's colors reach the cards", () => {
    render(<ReactFlow colorMode={CANVAS_COLOR_MODE} nodes={[]} />);
    const surface = document.querySelector(".react-flow")!;
    expect(surface).not.toHaveClass("light");
    expect(surface).not.toHaveClass("dark");
  });
});
