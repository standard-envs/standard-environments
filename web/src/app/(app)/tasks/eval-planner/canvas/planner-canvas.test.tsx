import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { beforeAll, expect, it } from "vitest";

import type { EvalPlan } from "@/data/eval-planner-client";
import { installReactFlowDom } from "@/test/react-flow";

import { PlannerCanvas } from "./planner-canvas";

beforeAll(installReactFlowDom);

const AT = { x: 0, y: 0 };

/** One stored component in scope. */
function component(id: string, more: object = {}) {
  return { id, kind: "service", label: id, scope: "in_scope", fidelity: "extended", position: AT, ...more };
}

/** Mount the canvas as the workspace does, with Show excluded held above it. */
function Held({ plan }: { plan: EvalPlan }) {
  const [shown, setShown] = useState(false);
  return <PlannerCanvas plan={plan} showExcluded={shown} onShowExcluded={setShown} />;
}

/** Render a plan holding these nodes and wait for React Flow to measure them. */
async function draw(nodes: object[], more: object = {}) {
  const view = render(<Held plan={{ id: "shop", name: "Shop", graph: { nodes, edges: [] }, ...more }} />);
  await act(async () => {});
  return view;
}

/** One card by the name React Flow announces. */
function card(name: string) {
  return screen.getByRole("group", { name });
}

it.each([
  ["service", "Service"], ["database", "Database"], ["workflow_ci", "Workflow / CI"], ["bot_channel", "Bot / Channel"],
  ["external_saas", "External SaaS"], ["mcp_server", "MCP Server"], ["agent_harness", "Agent Harness"], ["state_collector", "State Grabber"],
])("names a %s card", async (kind, label) => {
  await draw([component("one", { kind })]);
  expect(within(card("one")).getByText(label)).toBeVisible();
});

it("shows every fact of an included component", async () => {
  await draw([component("mail", {
    label: "Gmail API", description: "Outbound Gmail calls", repo: "shop", user_locked: true, human_in_loop: true,
    intercept_mode: "dns_tls_cert", hardcoded_host: "gmail.googleapis.com", methods: ["send", "list"], ports: ["5433", "80"],
  }), component("db", { ports: ["5432"] })], {
    conversion: { items: [{ node_id: "mail", resolution: "reuse_emulator", match_name: "email" }] },
    seed_plan: { items: [{ node_id: "mail", capture_policy: "non_rewindable_live_capture" }] },
  });
  const mail = card("Gmail API");
  for (const fact of [
    "Ext", "Outbound Gmail calls", "shop", "Reuse emulator: email", "TLS: gmail.googleapis.com", "Human/bot loop", "2 methods", "5433", "Non-rewindable seed",
  ]) expect(within(mail).getByText(fact)).toBeVisible();
  expect(within(mail).getByRole("img", { name: "Kept on rescan" })).toBeVisible();
  expect(mail).not.toHaveTextContent("80");
  expect(within(card("db")).getByText("5432")).toBeVisible();
});

it("says where to look for a grabber with no script, and names the script of a ready one", async () => {
  await draw([
    component("linear", { kind: "state_collector", collector_meta: { detected_scripts: ["gym/services/linear.mjs"] } }),
    component("gmail", { kind: "state_collector" }),
  ], { seed_plan: { collectors: [
    { node_id: "linear", status: "ready_detected" },
    { node_id: "gmail", status: "needs_script", fact_finding: { files: ["shop/mail/client.py"], env_vars: ["GMAIL_TOKEN"] } },
  ] } });
  expect(within(card("linear")).getByText("Ready: services/linear.mjs")).toBeVisible();
  const gmail = within(card("gmail"));
  for (const fact of ["Fact-finding · Needs grabber", "src: client.py", "env: GMAIL_TOKEN"]) expect(gmail.getByText(fact)).toBeVisible();
});

it("brings excluded components back marked Off, without the facts that no longer apply", async () => {
  await draw([component("api"), component("mail", { scope: "out_of_scope", fidelity: "off", human_in_loop: true })]);
  expect(screen.queryByRole("group", { name: "mail" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Show excluded (1)" }));
  await screen.findByRole("group", { name: "mail" });
  expect(within(card("mail")).getByText("Off / Excluded")).toBeVisible();
  expect(card("mail")).not.toHaveTextContent(/Human\/bot loop|Ext/);
  fireEvent.click(screen.getByRole("button", { name: "Hide excluded (1)" }));
  expect(screen.queryByRole("group", { name: "mail" })).toBeNull();
});

it("shows a note's mode and text", async () => {
  await draw([component("n", { kind: "human_note", label: "State note", note_kind: "expected_state", note_text: "Start with 3 open tickets" })]);
  expect(card("State note")).toHaveTextContent("State note");
  expect(within(card("State note")).getByText("Start with 3 open tickets")).toBeVisible();
});

it("draws a component and a note whose stored words are names every object has", async () => {
  await draw([
    component("odd", { kind: "constructor", position: null }),
    component("n", { kind: "human_note", label: "Odd note", note_kind: "valueOf", note_text: "Reply yes" }),
  ], { conversion: { items: [{ node_id: "odd", resolution: "toString", match_name: "pome" }] } });
  expect(within(card("odd")).getByText("Service")).toBeVisible();
  expect(card("odd")).not.toHaveTextContent("pome");
  expect(card("Odd note")).toHaveTextContent("Behavior note");
});

it("draws each visible card in the minimap", async () => {
  const { container } = await draw([component("api"), component("db"), component("off", { scope: "out_of_scope" })]);
  await waitFor(() => expect(container.querySelectorAll(".react-flow__minimap-node")).toHaveLength(2));
});

it("adds no theme class, which would put HeroUI's own colors back inside the canvas", async () => {
  await draw([component("api")]);
  expect(screen.getByRole("application")).not.toHaveClass("light");
  expect(screen.getByRole("application")).not.toHaveClass("dark");
});

it("selects a card, and neither moves nor deletes it", async () => {
  await draw([component("api")]);
  const api = card("api");
  fireEvent.click(api);
  expect(api).toHaveClass("selected");
  expect(api).not.toHaveClass("draggable");
  const before = api.style.transform;
  fireEvent.keyDown(api, { key: "ArrowRight" });
  fireEvent.keyDown(document, { key: "Backspace", code: "Backspace" });
  fireEvent.keyUp(document, { key: "Backspace", code: "Backspace" });
  await act(async () => {});
  expect(card("api").style.transform).toBe(before);
});

it("stays unmovable and unlinkable after the lock button is pressed twice", async () => {
  await draw([component("api")]);
  const lock = screen.getByRole("button", { name: "Lock or unlock selection" });
  fireEvent.click(lock);
  fireEvent.click(card("api"));
  expect(card("api")).not.toHaveClass("selected");
  fireEvent.click(lock);
  expect(card("api")).not.toHaveClass("draggable");
  expect(card("api").querySelector(".connectable")).toBeNull();
});

it("says why the canvas is empty", async () => {
  const { unmount } = await draw([]);
  expect(screen.getByText("This plan has no components yet.")).toBeVisible();
  unmount();
  await draw([component("off", { scope: "out_of_scope" })]);
  expect(screen.getByText("Every component is excluded.")).toBeVisible();
});
