import { expect, it } from "vitest";

import type { EvalPlan } from "@/data/eval-planner-client";

import {
  buildScopeRequest, countEdits, fidelityHint, graphWith, isApp, nodeFidelity, noEdits, savedScope, scopeOptions, scopeReducer, scopeRequest,
  type NodeChoice, type ScopeEdits,
} from "./eval-planner-scope-input";

const SLACK = { kind: "app", nodeId: "manual-1", catalogId: "slack", label: "Slack" } as const;

/** One component as the service projects it, with fields an edit must never send back. */
function node(id: string, fields: Record<string, unknown> = {}) {
  return {
    id, label: id.toUpperCase(), kind: "service", repo: "acme/shop", scope: "in_scope", fidelity: "extended", origin: "discovered",
    scope_track: "app_runtime_services", citations: [{ repo: "acme/shop", path: "compose.yml", line: 3 }], override: {}, ...fields,
  };
}

/** One connection as the service projects it. */
function edge(id: string, source: string, target: string) {
  return { id, source, target, kind: "depends_on", label: "", origin: "discovered", user_locked: false, citations: [] };
}

/** A stored draft with this graph. */
function draft(nodes: unknown[], edges: object[] = [], profile: object | null = null): EvalPlan {
  return { id: "shop", name: "Checkout", graph: { nodes, edges }, scope_profile: profile };
}

it("keeps every saved component and connection by identity and appends the new app", () => {
  const plan = draft([node("api"), node("db")], [edge("api->db", "api", "db")]);
  expect(graphWith(plan, [SLACK])).toEqual({
    nodes: [{ id: "api" }, { id: "db" }, {
      id: "manual-1", kind: "mcp_server", label: "Slack", override: { match_name: "slack" }, user_locked: true, fidelity: "extended",
    }],
    edges: [{ id: "api->db", source: "api", target: "db" }],
  });
});

it.each([
  ["a component with no ID", [node("api"), node("")], []],
  ["a repeated component", [node("api"), node("api")], []],
  ["a repeated connection", [node("a"), node("b")], [edge("x", "a", "b"), edge("x", "b", "a")]],
  ["a connection to a missing component", [node("a")], [edge("x", "a", "gone")]],
  ["a connection with no ID", [node("a"), node("b")], [edge("", "a", "b")]],
])("refuses to resave a graph with %s", (_case, nodes, edges) => {
  expect(graphWith(draft(nodes, edges), [SLACK])).toBeNull();
});

it("drops saved apps and choices for missing components when rebased, and keeps the rest", () => {
  const edits: ScopeEdits = {
    ...noEdits(3), goal: "Refund twice", apps: [SLACK, { ...SLACK, nodeId: "manual-2", catalogId: "linear", label: "Linear" }],
    choices: new Map([["api", "off"], ["gone", "off"], ["manual-2", "simplified"]]),
  };
  const plan = draft([node("api"), node("other", { override: { match_name: "slack" } })]);
  const next = scopeReducer(edits, { type: "rebase", plan, version: 7 });
  expect(next.version).toBe(7);
  expect(next.apps.map((app) => app.catalogId)).toEqual(["linear"]);
  expect([...next.choices]).toEqual([["api", "off"], ["manual-2", "simplified"]]);
  expect(next.goal).toBe("Refund twice");
  // Someone else's Slack was saved, not this request's component, so no scope is owed for it.
  expect(next.scopeDue).toBeUndefined();
});

it("moves an app's choice to the component someone else saved it as", () => {
  const edits: ScopeEdits = { ...noEdits(3), apps: [SLACK], choices: new Map([["manual-1", "simplified"]]) };
  const next = scopeReducer(edits, { type: "rebase", plan: draft([node("other", { override: { match_name: "slack" } })]), version: 4 });
  expect([...next.choices]).toEqual([["other", "simplified"]]);
});

it.each<[string, [string, NodeChoice][], string, [string, NodeChoice][]]>([
  ["the saved component's own choice, made first", [["svc-slack", "off"], ["manual-1", "simplified"]], "extended", [["svc-slack", "off"]]],
  ["the saved component's own choice, made last", [["manual-1", "simplified"], ["svc-slack", "off"]], "extended", [["svc-slack", "off"]]],
  ["the staged app's choice over the saved exclusion", [["manual-1", "simplified"]], "off", [["svc-slack", "simplified"]]],
  ["in scope for a saved exclusion", [], "off", [["svc-slack", "in_scope"]]],
  ["nothing for an app already in scope", [], "extended", []],
])("carries %s to the component someone else saved", (_case, choices, fidelity, expected) => {
  const saved = draft([node("svc-slack", { override: { match_name: "slack" }, fidelity })]);
  const next = scopeReducer({ ...noEdits(1), apps: [SLACK], choices: new Map(choices) }, { type: "rebase", plan: saved, version: 2 });
  expect(next.apps).toEqual([]);
  expect([...next.choices]).toEqual(expected);
});

it("drops the choice to infer once the saved goal it needs is gone", () => {
  const edits: ScopeEdits = { ...noEdits(3), infer: true };
  expect(scopeReducer(edits, { type: "rebase", plan: draft([], [], { goal_text: "Refund twice" }), version: 4 }).infer).toBe(true);
  expect(countEdits(scopeReducer(edits, { type: "rebase", plan: draft([], [], { goal_text: " " }), version: 4 }))).toBe(0);
});

it("owes a scope after a rebase finds the component this draft sent", () => {
  const edits = { ...noEdits(3), apps: [SLACK] };
  const plan = draft([node("manual-1", { override: { match_name: "slack" } })]);
  expect(scopeReducer(edits, { type: "rebase", plan, version: 4 })).toMatchObject({ apps: [], scopeDue: true });
});

it("sends only changed fields and tells an unchanged session from a cleared one", () => {
  const sent = scopeRequest({ ...noEdits(3), goal: "" }, 5, "Retry billing");
  expect(sent).toEqual({ request_id: expect.any(String), expected_version: 5, goal_text: "", auto_convert: true });
  expect(scopeRequest({ ...noEdits(3), session: null }, 3, "Retry billing")).toHaveProperty("session_id", null);
  expect(scopeRequest({ ...noEdits(3), session: null }, 3, "Retry billing")).not.toHaveProperty("workflow_id");
  expect(countEdits({ ...noEdits(3), goal: "", session: null, separateDb: false })).toBe(3);
});

it("stages an app once and replaces a staged session", () => {
  const twice = [SLACK, { ...SLACK, nodeId: "manual-9" }].reduce((edits, item) => scopeReducer(edits, { type: "add", item }), noEdits(1));
  expect(twice.apps).toEqual([SLACK]);
  const sessions = ["a", "b"].map((sessionId) => ({ kind: "session", workflowId: "w", sessionId, label: sessionId }) as const);
  const last = sessions.reduce((edits, item) => scopeReducer(edits, { type: "add", item }), noEdits(1));
  expect(last.session).toEqual(sessions[1]);
});

it("reads an excluded component as off and skips rows without an ID", () => {
  const saved = savedScope(draft([node("api", { scope: "out_of_scope", fidelity: "simplified" }), node(" "), "text"]));
  expect(saved.nodes).toEqual([{
    id: "api", label: "API", kind: "service", repo: "acme/shop", scope: "out_of_scope",
    scopeTrack: "app_runtime_services", scopeReason: "", scopeLocked: false, provider: "",
    detectedScripts: [], reusableReady: false, fidelity: "off", appId: "",
  }]);
});

it("resolves effective fidelity with out_of_scope overriding explicit fidelity", () => {
  expect(nodeFidelity({ fidelity: "simplified", scope: "in_scope" })).toBe("simplified");
  expect(nodeFidelity({ fidelity: "simplified", scope: "out_of_scope" })).toBe("off");
  expect(nodeFidelity({ fidelity: "", scope: "out_of_scope" })).toBe("off");
  expect(nodeFidelity({ fidelity: "", scope: "in_scope" })).toBe("extended");
});

it("describes fidelity hints for workflows and state collectors", () => {
  expect(fidelityHint({ kind: "workflow_ci", provider: "", detectedScripts: [], reusableReady: false }, "simplified"))
    .toContain("deploy_run.py");
  expect(fidelityHint({ kind: "state_collector", provider: "", detectedScripts: ["a/b/harvest.py"], reusableReady: false }, "extended"))
    .toBe("Reuses b/harvest.py");
  expect(fidelityHint({ kind: "state_collector", provider: "", detectedScripts: [], reusableReady: true }, "extended"))
    .toBe("Built-in State Pack capture");
});

it("whitelists buildScopeRequest fields and drops unintended nulls", () => {
  expect(buildScopeRequest({
    preset: null, goal_text: null, workflow_id: null, reset_locks: false,
    session_id: null, fidelity_overrides: { api: "simplified" },
  }, 4)).toEqual({
    request_id: expect.any(String),
    expected_version: 4,
    session_id: null,
    fidelity_overrides: { api: "simplified" },
    auto_convert: true,
  });
});

it("parses cues, recommended presets, trace workflowId, and known ready collector statuses", () => {
  const saved = savedScope({
    id: "shop",
    name: "Checkout",
    graph: { nodes: [{ id: "untracked", kind: "service" }] },
    scope_profile: {
      goal_text: "g", preset: "pr_and_review", cues: ["cue-1"], recommended_presets: ["rex_delivery"],
      trace: { id: "trace-1", title: "Run 1", workflow_id: "wf-2" },
    },
    seed_plan: { collectors: [{ status: "ready_builtin" }, { status: "needs_script" }, { status: "failed" }, {}] },
  });
  expect(saved.nodes[0]?.scopeTrack).toBe("");
  expect(saved.cues).toEqual(["cue-1"]);
  expect(saved.recommendedPresets).toEqual(["rex_delivery"]);
  expect(saved.session).toEqual({ id: "trace-1", title: "Run 1", workflow_id: "wf-2", workflowId: "wf-2" });
  expect(saved.collectorCount).toBe(4);
  expect(saved.readyCollectors).toBe(1);
});

it.each([
  [{ catalogId: "slack", source: "mcp_servers", tier: "emulator" }, true],
  [{ catalogId: "slack", source: "mcp_servers", tier: "fake_app" }, true],
  [{ catalogId: "slack", source: "mcp_servers", tier: "app_library" }, true],
  [{ catalogId: "slack", source: "gym_template", tier: "emulator" }, false],
  [{ catalogId: "slack", source: "mcp_servers", tier: "local_utility" }, false],
  [{ catalogId: "", source: "mcp_servers", tier: "emulator" }, false],
  [{ catalogId: " slack", source: "mcp_servers", tier: "emulator" }, false],
])("offers %o as an app: %s", (row, offered) => {
  expect(isApp(row)).toBe(offered);
});

it("keeps the presets the scope request accepts", () => {
  const preset = { title: "Title", summary: "", capabilities: ["core_code_and_board"], separate_migration_db: true };
  const scope = { presets: [{ ...preset, id: "rex_delivery" }, { ...preset, id: "unknown" }], tracks: [{ id: "core_code_and_board", title: "Core" }] };
  expect(scopeOptions({ scope }).presets.map(({ id }) => id)).toEqual(["rex_delivery"]);
  expect(scopeOptions({ scope }).tracks).toEqual([{ id: "core_code_and_board", title: "Core", action_chain: "", description: "" }]);
  expect(scopeOptions(undefined)).toEqual({ presets: [], tracks: [] });
});
