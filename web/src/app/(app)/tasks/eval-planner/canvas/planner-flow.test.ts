import { describe, expect, it } from "vitest";

import { planToFlow } from "./planner-flow";

const AT = { x: 0, y: 0 };

/** One stored component, placed unless the test says otherwise. */
function component(id: string, more: object = {}) {
  return { id, kind: "service", label: id, scope: "in_scope", fidelity: "extended", position: AT, ...more };
}

/** One stored connection. */
function link(source: string, target: string, more: object = {}) {
  return { id: `${source}->${target}`, source, target, kind: "depends_on", label: "", origin: "discovered", ...more };
}

/** A plan holding this graph and, when given, its computed records. */
function plan(nodes: object[], edges: object[] = [], more: object = {}) {
  return { id: "shop", name: "Shop", graph: { nodes, edges }, ...more };
}

/** The ids drawn for a plan. */
function drawn(value: ReturnType<typeof plan>, showExcluded = false) {
  const flow = planToFlow(value, showExcluded);
  return { nodes: flow.nodes.map((node) => node.id), edges: flow.edges.map((edge) => edge.id), excluded: flow.excluded };
}

describe("what is drawn", () => {
  const mixed = plan(
    [component("api"), component("mail", { scope: "out_of_scope", fidelity: "off" }), component("note", { kind: "human_note", scope: "out_of_scope" })],
    [link("api", "mail"), link("note", "api"), link("api", "gone")],
  );

  it("hides excluded components and their connections, but keeps notes", () => {
    expect(drawn(mixed)).toEqual({ nodes: ["api", "note"], edges: ["note->api"], excluded: 1 });
  });

  it("draws excluded components and their connections when asked", () => {
    expect(drawn(mixed, true)).toEqual({ nodes: ["api", "mail", "note"], edges: ["api->mail", "note->api"], excluded: 1 });
  });

  it("skips a record with no id and survives a plan with no graph", () => {
    expect(drawn(plan([component("api"), { kind: "service" }, null as unknown as object])).nodes).toEqual(["api"]);
    expect(planToFlow({ id: "blank", name: "Blank" }, false)).toEqual({ nodes: [], edges: [], excluded: 0 });
  });
});

describe("connections", () => {
  /** Draw one connection between two components. */
  function edge(more: object, target: object = component("db")) {
    return planToFlow(plan([component("api"), target], [link("api", "db", more)]), false).edges[0];
  }

  it.each([
    ["a found link", { kind: "db_query" }, "var(--faint)", 1.5, undefined, false],
    ["an API link", { kind: "http_api" }, "var(--faint)", 1.5, undefined, true],
    ["a trigger", { kind: "triggers_workflow" }, "var(--faint)", 1.5, undefined, true],
    ["a human channel", { kind: "human_channel" }, "var(--faint)", 1.5, undefined, true],
    ["a hand-made link", { origin: "user_manual" }, "var(--accent)", 2, undefined, false],
    ["a grabber link", { kind: "collects_state", origin: "user_manual" }, "var(--cost)", 1.6, "5 3", true],
    ["a note link", { kind: "annotates", origin: "user_manual" }, "var(--warn)", 2, undefined, false],
  ])("draws %s", (_name, more, stroke, strokeWidth, strokeDasharray, animated) => {
    const { style, animated: moves, markerEnd } = edge(more);
    expect(style).toEqual(strokeDasharray ? { stroke, strokeWidth, strokeDasharray } : { stroke, strokeWidth });
    expect(moves).toBe(animated);
    expect(markerEnd).toMatchObject({ type: "arrowclosed", color: stroke });
  });

  it("labels a link with its own words, else its kind, and leaves a wordless note link blank", () => {
    expect(edge({ label: "team board DB" }).label).toBe("team board DB");
    expect(edge({ kind: "mcp_tool" }).label).toBe("mcp_tool");
    expect(edge({ kind: "annotates" }).label).toBe("");
  });

  it("keeps saved handles and runs down to a note placed below its component", () => {
    expect(edge({ source_handle: "bottom", target_handle: "left" })).toMatchObject({ sourceHandle: "bottom", targetHandle: "left" });
    const note = { kind: "human_note", position: { x: 0, y: 71 } };
    expect(edge({}, component("db", note))).toMatchObject({ sourceHandle: "bottom", targetHandle: "top" });
    expect(edge({}, component("db", { ...note, position: { x: 0, y: 70 } }))).not.toHaveProperty("sourceHandle");
  });

  it("ignores a saved handle that no card has, which would leave the link undrawn", () => {
    expect(edge({ source_handle: "centre" })).not.toHaveProperty("sourceHandle");
  });
});

describe("component facts", () => {
  /** The data one card gets. */
  function card(node: object, more: object = {}) {
    const first = planToFlow(plan([node], [], more), true).nodes[0];
    if (first.type !== "component") throw new Error("expected a component card");
    return first.data;
  }

  it.each([
    ["ready_builtin", "ready"], ["ready_detected", "ready"], ["needs_script", "needs_script"], ["synthetic_fixture", "synthetic_fixture"],
    ["capture_failed", "needs_script"],
  ])("reads a grabber's %s from the seed plan over its own empty script list", (status, expected) => {
    const grabber = component("grab", { kind: "state_collector", collector_meta: { detected_scripts: [] } });
    expect(card(grabber, { seed_plan: { collectors: [{ node_id: "grab", status }] } }).grabber?.status).toBe(expected);
  });

  it("judges a grabber the seed plan does not list by its own scripts", () => {
    const grabber = component("grab", { kind: "state_collector", collector_meta: { detected_scripts: ["ops/pull.py"] } });
    expect(card(grabber).grabber?.status).toBe("ready");
    expect(card({ ...grabber, collector_meta: null }).grabber?.status).toBe("needs_script");
    expect(card({ ...grabber, collector_meta: { detected_scripts: [] } }).grabber?.status).toBe("needs_script");
    expect(card({ ...grabber, fidelity: "simplified" }).grabber?.status).toBe("synthetic_fixture");
  });

  it("joins the conversion match and the seed policy by component", () => {
    const facts = card(component("api"), {
      conversion: { items: [{ node_id: "other", resolution: "build_new_fake" }, { node_id: "api", resolution: "reuse_emulator", match_name: "pome" }] },
      seed_plan: { items: [{ node_id: "api", capture_policy: "non_rewindable_live_capture" }] },
    });
    expect(facts).toMatchObject({ match: { resolution: "reuse_emulator", match_name: "pome" }, nonRewindable: true });
  });

  it("counts notes linked either way", () => {
    /** One human note. */
    const note = (id: string) => component(id, { kind: "human_note" });
    const flow = planToFlow(plan([component("api"), note("a"), note("b"), component("db")], [link("a", "api"), link("api", "b"), link("api", "db")]), false);
    expect(flow.nodes.filter((node) => node.type === "component").map((node) => node.data.notes)).toEqual([2, 0]);
  });
});

describe("components without a position", () => {
  const bare = { position: null };

  it("lays them out in columns by kind, six to a column", () => {
    const services = Array.from({ length: 7 }, (_, index) => component(`s${index}`, bare));
    const flow = planToFlow(plan([component("grab", { kind: "state_collector", ...bare }), ...services, component("agent", { kind: "agent_harness", ...bare })]), false);
    const at = new Map(flow.nodes.map((node) => [node.id, node.position]));
    expect(at.get("agent")).toEqual({ x: 40, y: 40 });
    expect(at.get("s0")).toEqual({ x: 410, y: 40 });
    expect(at.get("s5")).toEqual({ x: 410, y: 940 });
    expect(at.get("s6")).toEqual({ x: 720, y: 40 });
    expect(at.get("grab")).toEqual({ x: 1090, y: 40 });
  });

  it("puts them under the placed cards, and excluded ones under those, wherever Show excluded stands", () => {
    const value = plan([component("placed", { position: { x: 5, y: 700 } }), component("off", { scope: "out_of_scope", ...bare }), component("new", bare)]);
    const at = Object.fromEntries(planToFlow(value, true).nodes.map((node) => [node.id, node.position]));
    expect(at).toEqual({ placed: { x: 5, y: 700 }, new: { x: 40, y: 880 }, off: { x: 40, y: 1060 } });
    expect(planToFlow(value, false).nodes.find((node) => node.id === "new")?.position).toEqual(at.new);
  });
});
