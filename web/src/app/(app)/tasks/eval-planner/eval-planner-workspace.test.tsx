import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { PRESETS, setIdentity } from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";

import { EvalPlannerWorkspace } from "./eval-planner-workspace";

const USER = PRESETS.lab.userId;
const NOTICE = `refinement_evals:${USER}`;
const ROOT = "/tasks?section=eval-planner&docs=tasks";
const PLANS = "/eval-planner/plans";
const SAVE = "/eval-artifacts/eval-plans/shop/save";
const RECEIPT = { id: "copy-1", section: "eval-plans", revision: "a".repeat(64) };
const LINK = "/tasks?section=eval-library&view=artifacts&artifactSection=eval-plans&artifact=copy-1";
const SHOP = { id: "shop", name: "Checkout" };
const OTHER = { id: "bank", name: "Refunds" };
const WORKFLOW = "12345678-1234-4234-8234-123456789abc";
const SECOND_WORKFLOW = "87654321-4321-4321-8321-cba987654321";
const UUID = expect.stringMatching(/^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/);

vi.mock("next/navigation", async () => {
  const { useSyncExternalStore } = await import("react");
  /** Next notifies search parameter readers when replaceState changes the URL. */
  function subscribe(listener: () => void) {
    window.addEventListener("popstate", listener);
    return () => window.removeEventListener("popstate", listener);
  }
  return { useSearchParams: () => new URLSearchParams(useSyncExternalStore(subscribe, () => window.location.search)) };
});

/** Return the versioned owner projection with distinct graph and conversion counts. */
function detail(version = 3, plan = SHOP, saved = false) {
  return {
    format: 1, version, warnings: [],
    plan: {
      ...plan, sources: [], notes: [], checks: [],
      graph: {
        nodes: [{ id: "api", kind: "service" }, { id: "db", kind: "data_store" }, { id: "seed", kind: "state_collector" }],
        edges: [{ id: "edge", source: "api", target: "db" }],
      },
      scope_profile: { goal_text: "Retry billing", preset: "smart_default" },
      conversion: { collector_count: 1, gap_count: 2 },
      seed_plan: { collectors: [{ node_id: "seed", target_label: `${plan.name} collector`, status: "ready_builtin", timing: "pre_run" }] },
      ...(saved && { eval_artifact: RECEIPT }),
    },
  };
}

/** Route real client calls to the configured HTTP answers. */
function open(search = "", answers: Record<string, () => Response | Promise<Response>> = {}) {
  const writes: { path: string; body: Record<string, unknown> }[] = [];
  const reads: string[] = [];
  const urls: string[] = [];
  const routes = new Map(Object.entries(answers));
  vi.stubGlobal("fetch", async (input: string, init?: RequestInit) => {
    const path = new URL(input, location.origin).pathname.replace("/api/ge/refinement", "");
    urls.push(String(input));
    const method = init?.method ?? "GET";
    if (method === "POST") writes.push({ path, body: JSON.parse(String(init?.body)) });
    else reads.push(path);
    const answer = routes.get(`${method} ${path}`);
    if (answer) return answer();
    if (path === "/status") return Response.json({ configured: true });
    if (path === PLANS) return Response.json({ format: 1, plans: [SHOP, OTHER] });
    if (path === PLANS + "/shop") return Response.json(detail());
    if (path === PLANS + "/bank") return Response.json(detail(5, OTHER));
    if (path === "/eval-planner/catalog") return Response.json({ format: 1, catalog: { counts: { total_indexed: 1 } } });
    if (path === "/eval-planner/catalog/search") return Response.json({
      format: 1, search: { offset: 0, limit: 60, has_more: false, total_matches: 1, items: [{ id: "cart", tier: "emulator" }] },
    });
    if (path === "/api/ge/trace-folders") return Response.json([]);
    if (path === "/eval-planner/traces") return Response.json({ format: 1, sessions: [] });
    if (path.endsWith("/brief")) return Response.json({ format: 1, brief: { markdown: "Preview contents" } });
    throw new Error(`Unexpected ${method} ${path}`);
  });
  visitFresh(ROOT + search);
  const { Wrapper, client } = liveWrapper();
  render(<EvalPlannerWorkspace userId={USER} />, { wrapper: Wrapper });
  return { writes, reads, routes, client, urls };
}

/** Press a named control. */
function press(name: string) {
  fireEvent.click(screen.getByRole("button", { name }));
}

/** Send a live notice to the mounted owner. */
function refresh() {
  act(() => emitChange([NOTICE]));
}

beforeEach(() => {
  installFakeEventSource();
  setIdentity(PRESETS.lab);
  const replace = window.history.replaceState.bind(window.history);
  vi.spyOn(window.history, "replaceState").mockImplementation((...args) => {
    replace(...args);
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("opens the selected draft's seeds from a view link", async () => {
  open("&plan=shop&view=seeds");
  expect(await screen.findByRole("region", { name: "Seeds and grabbers" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Seeds" })).toHaveAttribute("aria-pressed", "true");
  expect(location.search).toBe("?section=eval-planner&docs=tasks&plan=shop&view=seeds");
});

it("switches between all views while preserving the draft and other URL parameters", async () => {
  open("&plan=shop");
  expect(await screen.findByText("Retry billing")).toBeVisible();
  press("App Library");
  expect(await screen.findByText("cart")).toBeVisible();
  press("Traces");
  expect(await screen.findByText("Choose a workflow to see its recorded sessions.")).toBeVisible();
  press("Convert");
  expect(await screen.findByRole("region", { name: "Eval Planner conversion" })).toBeVisible();
  press("Seeds");
  expect(screen.getByRole("region", { name: "Seeds and grabbers" })).toBeVisible();
  press("Previews");
  expect(await screen.findByText("Preview contents")).toBeVisible();
  expect(location.search).toBe("?section=eval-planner&docs=tasks&plan=shop&view=previews");
  press("Plan");
  expect(screen.getByText("Retry billing")).toBeVisible();
});

it.each([
  ["convert", "Eval Planner conversion"],
  ["seeds", "Seeds and grabbers"],
])("hydrates %s for the selected draft and keeps the view on draft changes", async (view, region) => {
  open(`&plan=shop&view=${view}`);
  expect(await screen.findByRole("region", { name: region })).toBeVisible();
  fireEvent.change(screen.getByLabelText("Draft"), { target: { value: "bank" } });
  await waitFor(() => expect(location.search).toContain(`plan=bank&view=${view}`));
  const content = await screen.findByRole("region", { name: region });
  expect(await within(content).findByText(view === "seeds" ? "Refunds collector" : "Refunds")).toBeVisible();
});

it.each(["convert", "seeds", "previews"])("prompts for a draft in %s without reading an empty ID", async (view) => {
  const { reads, writes } = open(`&view=${view}`);
  expect(await screen.findByText("Choose a draft to inspect it.")).toBeVisible();
  expect(reads.filter((path) => path.startsWith(PLANS + "/"))).toEqual([]);
  expect(writes).toEqual([]);
});

it.each(["convert", "seeds", "previews"])("hides %s for missing or invalid drafts", async (view) => {
  const { reads, writes } = open(`&plan=UPPER&view=${view}`);
  expect(await screen.findByText("Draft not found.")).toBeVisible();
  expect(reads.filter((path) => path.startsWith(PLANS + "/"))).toEqual([]);
  expect(writes).toEqual([]);
});

it.each([["", "App Library"], ["&plan=shop", "Plan"]])("falls back for unknown views with selection %s", async (plan, label) => {
  open(`${plan}&view=unknown`);
  expect(await screen.findByRole("button", { name: label })).toHaveAttribute("aria-pressed", "true");
});

it("updates the preview when the displayed draft version changes", async () => {
  const { routes, writes } = open("&plan=shop&view=previews");
  expect(await screen.findByText("Preview contents")).toBeVisible();
  expect(writes.filter(({ path }) => path.endsWith("/brief"))).toHaveLength(1);
  routes.set("GET /eval-planner/plans/shop", () => Response.json(detail(4)));
  refresh();
  await waitFor(() => expect(writes.filter(({ path }) => path.endsWith("/brief"))).toHaveLength(2));
  fireEvent.change(screen.getByLabelText("Draft"), { target: { value: "bank" } });
  await waitFor(() => expect(writes.some(({ path }) => path === PLANS + "/bank/brief")).toBe(true));
  expect(location.search).toContain("plan=bank&view=previews");
});

it("waits for the workflow list before marking Traces as loaded", async () => {
  let resolve!: (response: Response) => void;
  const pending = new Promise<Response>((done) => { resolve = done; });
  open("&view=traces", { "GET /api/ge/trace-folders": () => pending });
  expect(await screen.findByText("Loading workflows…")).toBeVisible();
  expect(loads()).toHaveLength(0);
  await act(async () => resolve(Response.json([])));
  expect(await screen.findByText("Choose a workflow to see its recorded sessions.")).toBeVisible();
  await waitFor(() => expect(loads()).toHaveLength(1));
});

it("shows only owned workflows and resets session selection when the workflow changes", async () => {
  const folder = (folder_id: string, owner_id: string, name: string) => ({ folder_id, owner_id, name, created_at: "2027-01-01T00:00:00Z" });
  const { writes, urls } = open("&view=traces", {
    "GET /api/ge/trace-folders": () => Response.json([
      folder(WORKFLOW, USER, "First workflow"), folder(SECOND_WORKFLOW, USER, "Second workflow"),
      folder("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "someone-else", "Shared workflow"),
    ]),
    "GET /eval-planner/traces": () => Response.json({ format: 1, sessions: [{ id: "session-1", title: "First session" }] }),
  });
  expect(await screen.findByRole("button", { name: "First session" })).toBeVisible();
  expect(screen.queryByRole("option", { name: "Shared workflow" })).toBeNull();
  press("First session");
  expect(screen.getByText("Selected session: session-1")).toBeVisible();
  fireEvent.change(screen.getByLabelText("Workflow"), { target: { value: SECOND_WORKFLOW } });
  expect(screen.queryByText("Selected session: session-1")).toBeNull();
  await waitFor(() => expect(urls.some((url) => url.includes(`workflow_id=${SECOND_WORKFLOW}`))).toBe(true));
  expect(writes).toEqual([]);
});

it("removes a revoked workflow and its session after a live folder update", async () => {
  const { routes } = open("&view=traces", {
    "GET /api/ge/trace-folders": () => Response.json([
      { folder_id: WORKFLOW, owner_id: USER, name: "First workflow", created_at: "2027-01-01T00:00:00Z" },
    ]),
    "GET /eval-planner/traces": () => Response.json({ format: 1, sessions: [{ id: "session-1", title: "First session" }] }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "First session" }));
  expect(screen.getByText("Selected session: session-1")).toBeVisible();
  routes.set("GET /api/ge/trace-folders", () => Response.json([]));
  act(() => emitChange([`trace_folders:${USER}`]));
  expect(await screen.findByText("Choose a workflow to see its recorded sessions.")).toBeVisible();
  expect(screen.queryByText("Selected session: session-1")).toBeNull();
  expect(screen.queryByRole("button", { name: "First session" })).toBeNull();
});

it("hides cached workflows when access is refused and lets the owner retry", async () => {
  const { routes } = open("&view=traces", {
    "GET /api/ge/trace-folders": () => Response.json([
      { folder_id: WORKFLOW, owner_id: USER, name: "First workflow", created_at: "2027-01-01T00:00:00Z" },
    ]),
    "GET /eval-planner/traces": () => Response.json({ format: 1, sessions: [{ id: "session-1", title: "First session" }] }),
  });
  expect(await screen.findByRole("button", { name: "First session" })).toBeVisible();
  routes.set("GET /api/ge/trace-folders", () => Response.json({ detail: "Workflow access denied." }, { status: 403 }));
  act(() => emitChange([`trace_folders:${USER}`]));
  expect(await screen.findByText("Workflow access denied.")).toBeVisible();
  expect(screen.queryByRole("button", { name: "First session" })).toBeNull();
  routes.set("GET /api/ge/trace-folders", () => Response.json([]));
  press("Retry");
  expect(await screen.findByText("Choose a workflow to see its recorded sessions.")).toBeVisible();
});

it("hides a refused selected draft in previews after a live refresh", async () => {
  const { routes, writes } = open("&plan=shop&view=previews");
  expect(await screen.findByText("Preview contents")).toBeVisible();
  routes.set("GET /eval-planner/plans/shop", () => Response.json({ detail: "Session denied." }, { status: 403 }));
  refresh();
  expect(await screen.findByText("Session denied.")).toBeVisible();
  expect(screen.queryByText("Preview contents")).toBeNull();
  expect(writes.filter(({ path }) => path.endsWith("/brief"))).toHaveLength(1);
});

it("opens the catalog without drafts and creates a named plan in place", async () => {
  const { writes } = open("", {
    "GET /eval-planner/plans": () => Response.json({ format: 1, plans: [] }),
    "POST /eval-planner/plans": () => Response.json(detail(1)),
  });
  expect(await screen.findByText("cart")).toBeVisible();
  expect(screen.getByText("No drafts yet.")).toBeVisible();
  press("New draft");
  fireEvent.change(screen.getByLabelText("Draft name"), { target: { value: " Checkout " } });
  press("Create draft");
  expect(await screen.findByRole("heading", { name: "Checkout" })).toBeVisible();
  expect(writes).toEqual([{ path: PLANS, body: { request_id: UUID, name: "Checkout" } }]);
  expect(location.search).toBe("?section=eval-planner&docs=tasks&plan=shop&view=plan");
});

it("honors explicit catalog view, retains the selection and reads the stored receipt", async () => {
  open("&plan=shop&view=catalog", { "GET /eval-planner/plans/shop": () => Response.json(detail(3, SHOP, true)) });
  expect(await screen.findByText("cart")).toBeVisible();
  expect(screen.queryByText("Retry billing")).toBeNull();
  press("Plan");
  expect(await screen.findByText("Retry billing")).toBeVisible();
  expect(screen.getByText("smart_default")).toBeVisible();
  expect(screen.getByText("3 nodes")).toBeVisible();
  expect(screen.getByText("1 edge")).toBeVisible();
  expect(screen.getByText("1 collector")).toBeVisible();
  expect(screen.getByText("2 gaps")).toBeVisible();
  expect(screen.getByRole("link", { name: "Open saved artifact" })).toHaveAttribute("href", LINK);
  expect(location.search).toBe("?section=eval-planner&docs=tasks&plan=shop&view=plan");
});

it.each(["", "../bad", "UPPER"])("rejects an invalid plan=%s before detail reads or actions", async (id) => {
  const { reads } = open("&plan=" + id);
  expect(await screen.findByText("Draft not found.")).toBeVisible();
  expect(reads.filter((path) => path.startsWith(PLANS + "/"))).toEqual([]);
  expect(screen.queryByRole("button", { name: /Retry|Save to library|Delete draft/ })).toBeNull();
});

it("drops stale content and an open confirmation after a live 404 and keeps receiving changes", async () => {
  const { routes } = open("&plan=shop");
  expect(await screen.findByText("Retry billing")).toBeVisible();
  expect(streamSubjects()).toContain(NOTICE);
  press("Delete draft");
  routes.set("GET /eval-planner/plans/shop", () => Response.json({}, { status: 404 }));
  routes.set("GET /eval-planner/plans", () => Response.json({ format: 1, plans: [SHOP] }));
  refresh();
  expect(await screen.findByText("Draft not found.")).toBeVisible();
  expect(screen.queryByRole("option", { name: "Refunds" })).toBeNull();
  expect(screen.queryByText("Retry billing")).toBeNull();
  expect(screen.queryByRole("button", { name: /Retry|Save to library|Delete draft|Confirm delete/ })).toBeNull();
  routes.delete("GET /eval-planner/plans/shop");
  refresh();
  expect(await screen.findByText("Retry billing")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Confirm delete" })).toBeNull();
});

it.each([200, 408, 429, 503])("replays the exact save after an unreadable or failed HTTP %i despite a version change", async (status) => {
  const { routes, writes } = open("&plan=shop", { ["POST " + SAVE]: () => new Response("?", { status }) });
  fireEvent.click(await screen.findByLabelText("Include Builder scaffold"));
  press("Save to library");
  expect(await screen.findByRole("button", { name: "Retry save" })).toBeVisible();
  expect(writes).toEqual([{ path: SAVE, body: { request_id: UUID, expected_version: 3, include_scaffold: false } }]);
  routes.set("GET /eval-planner/plans/shop", () => Response.json(detail(4)));
  refresh();
  expect(await screen.findByText("Version 4")).toBeVisible();
  press("App Library");
  press("Plan");
  expect(screen.getByText("Retry uses version 3.")).toBeVisible();
  routes.set("POST " + SAVE, () => Response.json(RECEIPT));
  press("Retry save");
  expect(await screen.findByRole("link", { name: "Open saved artifact" })).toHaveAttribute("href", LINK);
  expect(writes[1]).toEqual(writes[0]);
});

it("reloads a newer version before allowing another save and surfaces a session refusal", async () => {
  const { routes, writes } = open("&plan=shop", {
    ["POST " + SAVE]: () => Response.json({ detail: { error: "newer_version", version: 4, summary: "Draft changed." } }, { status: 409 }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "Save to library" }));
  expect(await screen.findByRole("button", { name: "Reload draft" })).toBeVisible();
  expect(writes[0]?.body).toEqual({ request_id: UUID, expected_version: 3, include_scaffold: true });
  routes.set("GET /eval-planner/plans/shop", () => Response.json(detail(4)));
  press("Reload draft");
  expect(await screen.findByText("Version 4")).toBeVisible();
  routes.set("POST " + SAVE, () => Response.json({ detail: "Session denied." }, { status: 403 }));
  press("Save to library");
  expect(await screen.findByText("Session denied.")).toBeVisible();
  expect(writes[1]?.body).toEqual({ request_id: UUID, expected_version: 4, include_scaffold: true });
  expect(writes[1]?.body.request_id).not.toBe(writes[0]?.body.request_id);
});

it("cancels without a write and deletes just the draft version confirmed", async () => {
  const { writes } = open("&plan=shop", {
    "POST /eval-planner/plans/shop/delete": () => Response.json({ format: 1, deleted: "shop" }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "Delete draft" }));
  press("Cancel");
  expect(writes).toHaveLength(0);
  press("Delete draft");
  press("Confirm delete");
  await waitFor(() => expect(location.search).toBe("?section=eval-planner&docs=tasks&view=catalog"));
  expect(writes).toEqual([{ path: PLANS + "/shop/delete", body: { request_id: UUID, expected_version: 3, confirm: true } }]);
  expect(screen.queryByText("Retry billing")).toBeNull();
});

it("keeps draft reads and subscription off when refinement is disabled", async () => {
  const { reads } = open("", { "GET /status": () => Response.json({ configured: false }) });
  expect(await screen.findByText("Refinement is not switched on yet.")).toBeVisible();
  expect(reads).toEqual(["/status"]);
  expect(streamSubjects()).not.toContain(NOTICE);
});

/** Check page timing against the rendered draft list and active view. */
it.each(markCases("tasks-eval-planner"))("sends $marks page_load with $state", { timeout: 2000 }, async ({ state, marks }) => {
  const pending = () => new Promise<Response>(() => undefined);
  const failed = () => Response.json({}, { status: 503 });
  const unavailable = "Refinement is unavailable. Try again later.";
  const summary = "/eval-planner/catalog";
  const search = summary + "/search";
  const plan = PLANS + "/shop";
  const empty = () => Response.json({
    format: 1, search: { offset: 0, limit: 60, has_more: false, total_matches: 0, items: [] },
  });
  const states = new Map<string, [string, () => Response | Promise<Response>, string]>([
    ["drafts pending", [PLANS, pending, "Loading drafts…"]],
    ["drafts failed", [PLANS, failed, unavailable]],
    ["empty drafts", [PLANS, () => Response.json({ format: 1, plans: [] }), "No drafts yet."]],
    ["catalog summary pending", [summary, pending, "cart"]],
    ["catalog summary failed", [summary, failed, unavailable]],
    ["catalog search pending", [search, pending, "Loading catalog…"]],
    ["catalog search failed", [search, failed, unavailable]],
    ["catalog empty", [search, empty, "No catalog entries match."]],
    ["draft pending", [plan, pending, "Loading draft…"]],
    ["draft missing", [plan, () => Response.json({}, { status: 404 }), "Draft not found."]],
    ["draft loaded", [plan, () => Response.json(detail()), "Retry billing"]],
  ]);
  const [path, answer, message] = states.get(state)!;
  open(path === plan ? "&plan=shop" : "", { ["GET " + path]: answer });
  if (path !== PLANS) expect(await screen.findByRole("combobox", { name: "Draft" })).toBeVisible();
  if (path === PLANS || path === summary) expect(await screen.findByText("cart")).toBeVisible();
  expect(await screen.findByText(message)).toBeVisible();
  expect(loads()).toHaveLength(marks);
});

it("replaces a save receipt when the next live read reports a different library revision", async () => {
  const { routes } = open("&plan=shop", { ["POST " + SAVE]: () => Response.json(RECEIPT) });
  fireEvent.click(await screen.findByRole("button", { name: "Save to library" }));
  expect(await screen.findByText(RECEIPT.revision)).toBeVisible();
  const next = detail(3, SHOP, true);
  const revision = "b".repeat(64);
  next.plan.eval_artifact = { ...RECEIPT, revision };
  routes.set("GET /eval-planner/plans/shop", () => Response.json(next));
  refresh();
  expect(await screen.findByText(revision)).toBeVisible();
  expect(screen.queryByText(RECEIPT.revision)).toBeNull();
});

it("keeps the selected draft when a create reply arrives after a switch", { timeout: 2000 }, async () => {
  const reply = Promise.withResolvers<Response>();
  const { writes } = open("", { "POST /eval-planner/plans": () => reply.promise });
  fireEvent.click(await screen.findByRole("button", { name: "New draft" }));
  fireEvent.change(screen.getByLabelText("Draft name"), { target: { value: "Gift cards" } });
  press("Create draft");
  await waitFor(() => expect(writes).toHaveLength(1));
  fireEvent.change(screen.getByLabelText("Draft"), { target: { value: "bank" } });
  expect(await screen.findByRole("heading", { name: "Refunds" })).toBeVisible();
  reply.resolve(Response.json(detail(1, { id: "gift", name: "Gift cards" })));
  expect(await screen.findByRole("button", { name: "New draft" })).toBeVisible();
  expect(new URLSearchParams(location.search).get("plan")).toBe("bank");
});

it("keeps delete pinned through a live update, reloading before a fresh confirmation", async () => {
  const { writes, routes } = open("&plan=shop", {
    "POST /eval-planner/plans/shop/delete": () => Response.json({
      detail: { error: "newer_version", version: 4, summary: "Review version 4." },
    }, { status: 409 }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "Delete draft" }));
  routes.set("GET /eval-planner/plans/shop", () => Response.json(detail(4)));
  refresh();
  expect(await screen.findByText("Version 4")).toBeVisible();
  press("Confirm delete");
  expect(await screen.findByText("Review version 4.")).toBeVisible();
  expect(writes[0]?.body.expected_version).toBe(3);
  press("Reload draft");
  expect(await screen.findByRole("button", { name: "Delete draft" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Confirm delete" })).toBeNull();
});

it("lets the service judge long IDs and keeps the App Library usable after a list refusal", async () => {
  const id = "p".repeat(65);
  const { reads } = open("&plan=" + id, {
    ["GET " + PLANS + "/" + id]: () => Response.json({}, { status: 404 }),
    "GET /eval-planner/plans": () => Response.json({ detail: "List denied." }, { status: 403 }),
  });
  expect(await screen.findByText("Draft not found.")).toBeVisible();
  expect(reads).toContain(PLANS + "/" + id);
  expect(screen.getByText("List denied.")).toBeVisible();
  press("App Library");
  expect(await screen.findByText("cart")).toBeVisible();
});

it("leaves a deleted draft when its live 404 beats the confirmation reply", { timeout: 2000 }, async () => {
  const reply = Promise.withResolvers<Response>();
  const { routes, writes } = open("&plan=shop", { "POST /eval-planner/plans/shop/delete": () => reply.promise });
  fireEvent.click(await screen.findByRole("button", { name: "Delete draft" }));
  press("Confirm delete");
  await waitFor(() => expect(writes).toHaveLength(1));
  routes.set("GET /eval-planner/plans/shop", () => Response.json({}, { status: 404 }));
  refresh();
  expect(await screen.findByText("Draft not found.")).toBeVisible();
  await act(async () => reply.resolve(Response.json({ format: 1, deleted: "shop" })));
  await waitFor(() => expect(new URLSearchParams(location.search).get("plan")).toBeNull(), { timeout: 400 });
});

it("does not send a second delete to another draft or navigate on the first reply", { timeout: 2000 }, async () => {
  const reply = Promise.withResolvers<Response>();
  const { writes } = open("&plan=shop", { "POST /eval-planner/plans/shop/delete": () => reply.promise });
  fireEvent.click(await screen.findByRole("button", { name: "Delete draft" }));
  press("Confirm delete");
  await waitFor(() => expect(writes).toHaveLength(1));
  fireEvent.change(screen.getByLabelText("Draft"), { target: { value: "bank" } });
  expect(await screen.findByRole("heading", { name: "Refunds" })).toBeVisible();
  await act(async () => reply.resolve(Response.json({ format: 1, deleted: "shop" })));
  expect(new URLSearchParams(location.search).get("plan")).toBe("bank");
  expect(screen.queryByRole("button", { name: "Confirm delete" })).toBeNull();
  expect(writes).toHaveLength(1);
});

it("hides a refused draft after keeping its contents through a temporary outage", async () => {
  const { routes } = open("&plan=shop");
  expect(await screen.findByText("Version 3")).toBeVisible();
  routes.set("GET /eval-planner/plans/shop", () => Response.json({}, { status: 503 }));
  refresh();
  expect(await screen.findByText("Refinement is unavailable. Try again later.")).toBeVisible();
  expect(screen.getByText("Retry billing")).toBeVisible();
  routes.set("GET /eval-planner/plans/shop", () => Response.json({ detail: "Read denied." }, { status: 403 }));
  press("Retry");
  expect(await screen.findByText("Read denied.")).toBeVisible();
  expect(screen.queryByText("Retry billing")).toBeNull();
  expect(screen.queryByRole("button", { name: "Delete draft" })).toBeNull();
});

it("removes actions on a missing draft at delete time even without a live message", async () => {
  open("&plan=shop", {
    "POST /eval-planner/plans/shop/delete": () => Response.json({ detail: "Plan not found" }, { status: 404 }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "Delete draft" }));
  press("Confirm delete");
  expect(await screen.findByRole("alert")).toHaveTextContent("Draft not found.");
  expect(screen.queryByRole("button", { name: /Confirm delete|Retry/ })).toBeNull();
});

it("keeps a refused draft hidden when a save reply arrives late", { timeout: 2000 }, async () => {
  const reply = Promise.withResolvers<Response>();
  const { routes, client, writes } = open("&plan=shop", { ["POST " + SAVE]: () => reply.promise });
  fireEvent.click(await screen.findByRole("button", { name: "Save to library" }));
  await waitFor(() => expect(writes).toHaveLength(1));
  routes.set("GET /eval-planner/plans/shop", () => Response.json({ detail: "Read denied." }, { status: 403 }));
  refresh();
  expect(await screen.findByText("Read denied.")).toBeVisible();
  await act(async () => reply.resolve(Response.json(RECEIPT)));
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(screen.queryByText("Retry billing")).toBeNull();
  expect(screen.queryByRole("link", { name: "Open saved artifact" })).toBeNull();
  expect(screen.getByText("Read denied.")).toBeVisible();
});

it("checks availability once when opening and returning to the catalog", async () => {
  const { reads } = open();
  expect(await screen.findByText("cart")).toBeVisible();
  press("Plan");
  press("App Library");
  expect(await screen.findByText("cart")).toBeVisible();
  expect(reads.filter((path) => path === "/status")).toHaveLength(1);
});

it("keeps the catalog open with one Retry when a status refresh fails", async () => {
  const { client, routes } = open();
  expect(await screen.findByText("cart")).toBeVisible();
  routes.set("GET /status", () => Response.json({}, { status: 503 }));
  await act(async () => client.invalidateQueries({ queryKey: ["refinement-status", USER] }));
  expect(await screen.findAllByText("Could not refresh refinement status.")).toHaveLength(1);
  expect(screen.getByText("cart")).toBeVisible();
  routes.delete("GET /status");
  press("Retry");
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  expect(screen.getByText("cart")).toBeVisible();
});

it("drops a missing draft on save even if the next read fails", { timeout: 2000 }, async () => {
  const failed = Promise.withResolvers<void>();
  const { routes, client } = open("&plan=shop", {
    ["POST " + SAVE]: () => Response.json({ detail: "Eval artifact not found" }, { status: 404 }),
  });
  expect(await screen.findByText("Retry billing")).toBeVisible();
  routes.set("GET /eval-planner/plans/shop", () => {
    failed.resolve();
    return Response.json({}, { status: 503 });
  });
  routes.set("GET /eval-planner/plans", () => Response.json({ format: 1, plans: [OTHER] }));
  press("Save to library");
  expect(await screen.findByText("Draft not found.", {}, { timeout: 500 })).toBeVisible();
  await waitFor(() => expect(screen.queryByRole("option", { name: "Checkout" })).toBeNull());
  refresh();
  await failed.promise;
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(screen.getByRole("alert")).toHaveTextContent("Draft not found.");
  expect(screen.queryByText("Retry billing")).toBeNull();
  expect(screen.queryByRole("button", { name: /Retry|Save to library|Delete draft/ })).toBeNull();
  routes.delete("GET /eval-planner/plans/shop");
  routes.delete("GET /eval-planner/plans");
  refresh();
  expect(await screen.findByText("Retry billing")).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("ignores a stale read that arrives after a delete 404", { timeout: 2000 }, async () => {
  const reply = Promise.withResolvers<Response>();
  const started = Promise.withResolvers<void>();
  const { routes, client } = open("&plan=shop", {
    "POST /eval-planner/plans/shop/delete": () => Response.json({ detail: "Plan not found" }, { status: 404 }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "Delete draft" }));
  routes.set("GET /eval-planner/plans/shop", () => {
    started.resolve();
    return reply.promise;
  });
  refresh();
  await started.promise;
  press("Confirm delete");
  expect(await screen.findByText("Draft not found.")).toBeVisible();
  await act(async () => reply.resolve(Response.json(detail())));
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(screen.queryByText("Retry billing")).toBeNull();
  expect(screen.getByRole("alert")).toHaveTextContent("Draft not found.");
  routes.delete("GET /eval-planner/plans/shop");
  refresh();
  expect(await screen.findByText("Retry billing")).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("recovers an uncertain create after cancel and reopen without duplicating the draft", async () => {
  const { routes, writes } = open("", {
    "POST /eval-planner/plans": () => new Response("?", { status: 200 }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "New draft" }));
  fireEvent.change(screen.getByLabelText("Draft name"), { target: { value: " Checkout " } });
  press("Create draft");
  expect(await screen.findByRole("alert")).toBeVisible();
  press("Cancel");
  expect(screen.queryByLabelText("Draft name")).toBeNull();
  routes.set("POST /eval-planner/plans", () => Response.json(detail(1)));
  press("New draft");
  fireEvent.change(screen.getByLabelText("Draft name"), { target: { value: "Checkout" } });
  press("Create draft");
  expect(await screen.findByRole("heading", { name: "Checkout" })).toBeVisible();
  expect(writes[0]?.body).toEqual({ request_id: UUID, name: "Checkout" });
  expect(writes[1]).toEqual(writes[0]);

  press("New draft");
  expect(screen.getByLabelText("Draft name")).toHaveValue("");
  fireEvent.change(screen.getByLabelText("Draft name"), { target: { value: "Checkout" } });
  const second = detail(1, { id: "second", name: "Checkout" });
  routes.set("POST /eval-planner/plans", () => Response.json(second));
  routes.set("GET /eval-planner/plans/second", () => Response.json(second));
  press("Create draft");
  await waitFor(() => expect(new URLSearchParams(location.search).get("plan")).toBe("second"));
  expect(writes[2]?.body.request_id).not.toBe(writes[1]?.body.request_id);
});

it("keeps an uncertain create separate from a different name and a refused request", async () => {
  const { routes, writes } = open("", {
    "POST /eval-planner/plans": () => Response.json({}, { status: 503 }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "New draft" }));
  const name = screen.getByLabelText("Draft name");
  fireEvent.change(name, { target: { value: "Checkout" } });
  press("Create draft");
  expect(await screen.findByRole("alert")).toHaveTextContent("Refinement is unavailable.");
  routes.set("POST /eval-planner/plans", () => Response.json({ detail: "Invalid name" }, { status: 422 }));
  fireEvent.change(name, { target: { value: "Other" } });
  press("Create draft");
  expect(await screen.findByText("Invalid name")).toBeVisible();
  expect(writes[1]?.body).toEqual({ request_id: UUID, name: "Other" });
  expect(writes[1]?.body.request_id).not.toBe(writes[0]?.body.request_id);
  routes.set("POST /eval-planner/plans", () => Response.json({ detail: "Refused again" }, { status: 422 }));
  press("Create draft");
  expect(await screen.findByText("Refused again")).toBeVisible();
  expect(writes[2]?.body.request_id).not.toBe(writes[1]?.body.request_id);
  routes.set("POST /eval-planner/plans", () => Response.json(detail(1)));
  fireEvent.change(name, { target: { value: "Checkout" } });
  press("Create draft");
  expect(await screen.findByRole("heading", { name: "Checkout" })).toBeVisible();
  expect(writes[3]).toEqual(writes[0]);
});

it("waits for the current filter when drafts arrive during a catalog search", { timeout: 2000 }, async () => {
  const list = Promise.withResolvers<Response>();
  const search = Promise.withResolvers<Response>();
  const { routes } = open("", { ["GET " + PLANS]: () => list.promise });
  expect(await screen.findByText("cart")).toBeVisible();
  routes.set("GET /eval-planner/catalog/search", () => search.promise);
  press("Simulation");
  expect(await screen.findByText("Updating catalog…")).toBeVisible();
  list.resolve(Response.json({ format: 1, plans: [] }));
  expect(await screen.findByText("No drafts yet.")).toBeVisible();
  expect(loads()).toHaveLength(0);

  search.resolve(Response.json({
    format: 1, search: { offset: 0, limit: 60, has_more: false, total_matches: 0, items: [] },
  }));
  expect(await screen.findByText("No catalog entries match.")).toBeVisible();
  expect(loads()).toHaveLength(1);
});

it("marks retained catalog content when draft loading outlasts a failed refresh", { timeout: 2000 }, async () => {
  const list = Promise.withResolvers<Response>();
  const { routes, client } = open("", { ["GET " + PLANS]: () => list.promise });
  expect(await screen.findByText("cart")).toBeVisible();
  routes.set("GET /eval-planner/catalog/search", () => Response.json({}, { status: 503 }));
  await client.refetchQueries({ queryKey: ["eval-planner-catalog-search", USER] });
  expect(await screen.findByRole("alert")).toBeVisible();
  expect(loads()).toHaveLength(0);

  list.resolve(Response.json({ format: 1, plans: [] }));
  expect(await screen.findByText("No drafts yet.")).toBeVisible();
  expect(screen.getByText("cart")).toBeVisible();
  expect(loads()).toHaveLength(1);
});
