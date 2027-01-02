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

/** The query string Next has told its readers about, which can trail the URL. */
const told = vi.hoisted(() => ({ search: "" }));
vi.mock("next/navigation", async () => {
  const { useSyncExternalStore } = await import("react");
  /** Next notifies search parameter readers after replaceState changes the URL. */
  function subscribe(listener: () => void) {
    window.addEventListener("popstate", listener);
    return () => window.removeEventListener("popstate", listener);
  }
  return { useSearchParams: () => new URLSearchParams(useSyncExternalStore(subscribe, () => told.search)) };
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
    if (path === "/api/ge/repo-sources") return Response.json([]);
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
  tellSearch();
  const { Wrapper, client } = liveWrapper();
  render(<EvalPlannerWorkspace userId={USER} />, { wrapper: Wrapper });
  return { writes, reads, routes, client, urls };
}

/** Press a named control. */
function press(name: string) {
  fireEvent.click(screen.getByRole("button", { name }));
}

/** Switch to a tab by its name, whatever its badges say. */
function tab(name: string) {
  fireEvent.click(screen.getByRole("button", { name: (label) => label === name || label.startsWith(`${name} `) }));
}

/** Wait until this plan is selected and its own actions are on screen. */
async function opened(plan: string) {
  await waitFor(() => {
    expect(screen.getByLabelText("Eval plan")).toHaveValue(plan);
    expect(screen.getByRole("button", { name: "Delete plan" })).toBeVisible();
  });
}

/** Let search parameter readers see the current URL. */
function tellSearch() {
  told.search = window.location.search;
  window.dispatchEvent(new PopStateEvent("popstate"));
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
    tellSearch();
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
  const selected = screen.getByRole("button", { name: /^Seeds & Grabbers/ });
  expect(selected).toHaveAttribute("aria-pressed", "true");
  expect(selected).toHaveClass("bg-accent-dim", "text-accent");
  expect(selected).not.toHaveClass("bg-action-soft");
  expect(location.search).toBe("?section=eval-planner&docs=tasks&plan=shop&view=seeds");
});

it("names every planner view in bold, picked or not", async () => {
  open("&plan=shop&view=seeds");
  expect(await screen.findByRole("region", { name: "Seeds and grabbers" })).toBeVisible();
  for (const view of within(screen.getByRole("group", { name: "Eval planner views" })).getAllByRole("button")) {
    expect(view).toHaveClass("font-bold");
    expect(view).not.toHaveClass("font-semibold");
  }
});

it("switches between all six tabs while preserving the plan and other URL parameters", async () => {
  open("&plan=shop");
  expect(await screen.findByText("Retry billing")).toBeVisible();
  const names = within(screen.getByRole("group", { name: "Eval planner views" })).getAllByRole("button").map((button) => button.textContent);
  expect(names.map((name) => name?.replace(/ (?:\d.*|Ready|Live capture)?$/, ""))).toEqual([
    "Scope & Situation", "Canvas", "Convert & Gaps", "Seeds & Grabbers", "Rehearse & Export", "App library",
  ]);
  tab("App library");
  expect(await screen.findByText("cart")).toBeVisible();
  tab("Canvas");
  expect(await screen.findByRole("region", { name: "Canvas" })).toBeVisible();
  tab("Convert & Gaps");
  expect(await screen.findByRole("region", { name: "Eval Planner conversion" })).toBeVisible();
  tab("Seeds & Grabbers");
  expect(screen.getByRole("region", { name: "Seeds and grabbers" })).toBeVisible();
  tab("Rehearse & Export");
  expect(await screen.findByText("Preview contents")).toBeVisible();
  expect(location.search).toBe("?section=eval-planner&docs=tasks&plan=shop&view=export");
  tab("Scope & Situation");
  expect(screen.getByText("Retry billing")).toBeVisible();
});

it.each([
  ["plan", "Scope & Situation"], ["traces", "Scope & Situation"], ["previews", "Rehearse & Export"],
  ["convert", "Convert & Gaps"], ["seeds", "Seeds & Grabbers"], ["catalog", "App library"], ["unknown", "Scope & Situation"],
])("opens a saved view=%s link on %s", async (view, name) => {
  open(`&plan=shop&view=${view}`);
  await opened("shop");
  const pressed = within(screen.getByRole("group", { name: "Eval planner views" })).getAllByRole("button", { pressed: true });
  expect(pressed.map((button) => button.textContent?.startsWith(name))).toEqual([true]);
});

it.each([
  ["convert", "Eval Planner conversion"],
  ["seeds", "Seeds and grabbers"],
])("hydrates %s for the selected draft and keeps the view on draft changes", async (view, region) => {
  open(`&plan=shop&view=${view}`);
  expect(await screen.findByRole("region", { name: region })).toBeVisible();
  fireEvent.change(screen.getByLabelText("Eval plan"), { target: { value: "bank" } });
  await waitFor(() => expect(location.search).toContain(`plan=bank&view=${view}`));
  const content = await screen.findByRole("region", { name: region });
  expect(await within(content).findByText(view === "seeds" ? "Refunds collector" : "Refunds")).toBeVisible();
});

it("offers only the App library and a new plan when a link names a tab but no plan exists", async () => {
  const { reads, writes } = open("&view=seeds", { ["GET " + PLANS]: () => Response.json({ format: 1, plans: [] }) });
  expect(await screen.findByText("cart")).toBeVisible();
  expect(within(screen.getByRole("group", { name: "Eval planner views" })).getAllByRole("button")).toHaveLength(1);
  expect(screen.getByRole("button", { name: "New plan" })).toBeVisible();
  expect(reads.filter((path) => path.startsWith(PLANS + "/"))).toEqual([]);
  expect(writes).toEqual([]);
});

it.each(["convert", "seeds", "previews"])("hides %s for missing or invalid drafts", async (view) => {
  const { reads, writes } = open(`&plan=UPPER&view=${view}`);
  expect(await screen.findByText("Plan not found.")).toBeVisible();
  expect(reads.filter((path) => path.startsWith(PLANS + "/"))).toEqual([]);
  expect(writes).toEqual([]);
});

it("updates the preview when the displayed draft version changes", async () => {
  const { routes, writes } = open("&plan=shop&view=previews");
  expect(await screen.findByText("Preview contents")).toBeVisible();
  expect(writes.filter(({ path }) => path.endsWith("/brief"))).toHaveLength(1);
  routes.set("GET /eval-planner/plans/shop", () => Response.json(detail(4)));
  refresh();
  await waitFor(() => expect(writes.filter(({ path }) => path.endsWith("/brief"))).toHaveLength(2));
  fireEvent.change(screen.getByLabelText("Eval plan"), { target: { value: "bank" } });
  await waitFor(() => expect(writes.some(({ path }) => path === PLANS + "/bank/brief")).toBe(true));
  expect(location.search).toContain("plan=bank&view=export");
});

it("marks Scope & Situation as loaded with its plan, before the recorded sessions answer", async () => {
  const plan = Promise.withResolvers<Response>();
  open("&plan=shop&view=traces", {
    "GET /eval-planner/plans/shop": () => plan.promise,
    "GET /api/ge/trace-folders": () => new Promise<Response>(() => undefined),
  });
  expect(await screen.findByLabelText("Eval plan")).toHaveValue("shop");
  expect(loads()).toHaveLength(0);
  await act(async () => plan.resolve(Response.json(detail())));
  expect(await screen.findByText("Loading workflows…")).toBeVisible();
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

it("offers repositories alongside blank creation without a draft", async () => {
  open("", { "GET /eval-planner/plans": () => Response.json({ format: 1, plans: [] }) });
  expect(await screen.findByText("No plans yet.")).toBeVisible();
  press("New plan");
  expect(screen.getByRole("button", { name: "Create plan" })).toBeVisible();
  const repos = within(screen.getByRole("region", { name: "Repositories" }));
  expect(await repos.findByRole("link", { name: "Settings → Repositories" })).toHaveAttribute("href", "/settings?section=repositories");
  expect(repos.getByRole("button", { name: "Create draft from repos" })).toBeDisabled();
});

it("opens the catalog without drafts and creates a named plan in place", async () => {
  const { writes } = open("", {
    "GET /eval-planner/plans": () => Response.json({ format: 1, plans: [] }),
    "POST /eval-planner/plans": () => Response.json(detail(1)),
  });
  expect(await screen.findByText("cart")).toBeVisible();
  expect(screen.getByText("No plans yet.")).toBeVisible();
  press("New plan");
  fireEvent.change(screen.getByLabelText("Plan name"), { target: { value: " Checkout " } });
  press("Create plan");
  await opened("shop");
  expect(writes).toEqual([{ path: PLANS, body: { request_id: UUID, name: "Checkout" } }]);
  expect(location.search).toBe("?section=eval-planner&docs=tasks&plan=shop&view=scope");
});

it("honors explicit catalog view, retains the selection and reads the stored receipt", async () => {
  open("&plan=shop&view=catalog", { "GET /eval-planner/plans/shop": () => Response.json(detail(3, SHOP, true)) });
  expect(await screen.findByText("cart")).toBeVisible();
  expect(screen.queryByText("Retry billing")).toBeNull();
  tab("Scope & Situation");
  expect(await screen.findByText("Retry billing")).toBeVisible();
  expect(screen.getByRole("link", { name: /^Saved in Evals/ })).toHaveAttribute("href", LINK);
  expect(location.search).toBe("?section=eval-planner&docs=tasks&plan=shop&view=scope");
});

it.each(["", "../bad", "UPPER"])("rejects an invalid plan=%s before detail reads or actions", async (id) => {
  const { reads } = open("&plan=" + id);
  expect(await screen.findByText("Plan not found.")).toBeVisible();
  expect(reads.filter((path) => path.startsWith(PLANS + "/"))).toEqual([]);
  expect(screen.queryByRole("button", { name: /Retry|Save to Evals|Delete plan/ })).toBeNull();
});

it("drops stale content and an open confirmation after a live 404 and keeps receiving changes", async () => {
  const { routes } = open("&plan=shop");
  expect(await screen.findByText("Retry billing")).toBeVisible();
  expect(streamSubjects()).toContain(NOTICE);
  press("Delete plan");
  routes.set("GET /eval-planner/plans/shop", () => Response.json({}, { status: 404 }));
  routes.set("GET /eval-planner/plans", () => Response.json({ format: 1, plans: [SHOP] }));
  refresh();
  expect(await screen.findByText("Plan not found.")).toBeVisible();
  expect(screen.queryByRole("option", { name: "Refunds" })).toBeNull();
  expect(screen.queryByText("Retry billing")).toBeNull();
  expect(screen.queryByRole("button", { name: /Retry|Save to Evals|Delete plan|Confirm delete/ })).toBeNull();
  routes.delete("GET /eval-planner/plans/shop");
  refresh();
  expect(await screen.findByText("Retry billing")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Confirm delete" })).toBeNull();
});

it.each([200, 408, 429, 503])("replays the exact save after an unreadable or failed HTTP %i despite a version change", async (status) => {
  const { routes, writes } = open("&plan=shop", { ["POST " + SAVE]: () => new Response("?", { status }) });
  fireEvent.click(await screen.findByRole("button", { name: "Save to Evals" }));
  expect(await screen.findByRole("button", { name: "Retry save" })).toBeVisible();
  expect(writes).toEqual([{ path: SAVE, body: { request_id: UUID, expected_version: 3, include_scaffold: true } }]);
  routes.set("GET /eval-planner/plans/shop", () => Response.json(detail(4)));
  refresh();
  expect(await screen.findByText("Version 4")).toBeVisible();
  tab("App library");
  tab("Scope & Situation");
  expect(screen.getByText("Retry uses version 3.")).toBeVisible();
  routes.set("POST " + SAVE, () => Response.json(RECEIPT));
  press("Retry save");
  expect(await screen.findByRole("link", { name: /^Saved in Evals/ })).toHaveAttribute("href", LINK);
  expect(writes[1]).toEqual(writes[0]);
});

it("reloads a newer version before allowing another save and surfaces a session refusal", async () => {
  const { routes, writes } = open("&plan=shop", {
    ["POST " + SAVE]: () => Response.json({ detail: { error: "newer_version", version: 4, summary: "Draft changed." } }, { status: 409 }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "Save to Evals" }));
  expect(await screen.findByRole("button", { name: "Reload plan" })).toHaveClass("bg-default", "text-text");
  expect(writes[0]?.body).toEqual({ request_id: UUID, expected_version: 3, include_scaffold: true });
  routes.set("GET /eval-planner/plans/shop", () => Response.json(detail(4)));
  press("Reload plan");
  expect(await screen.findByText("Version 4")).toBeVisible();
  routes.set("POST " + SAVE, () => Response.json({ detail: "Session denied." }, { status: 403 }));
  press("Save to Evals");
  expect(await screen.findByText("Session denied.")).toBeVisible();
  expect(writes[1]?.body).toEqual({ request_id: UUID, expected_version: 4, include_scaffold: true });
  expect(writes[1]?.body.request_id).not.toBe(writes[0]?.body.request_id);
});

it("cancels without a write and deletes just the draft version confirmed", async () => {
  const { writes } = open("&plan=shop", {
    "POST /eval-planner/plans/shop/delete": () => Response.json({ format: 1, deleted: "shop" }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "Delete plan" }));
  press("Cancel");
  expect(writes).toHaveLength(0);
  press("Delete plan");
  press("Confirm delete");
  await waitFor(() => expect(location.search).toBe("?section=eval-planner&docs=tasks&view=scope&plan=bank"));
  expect(writes).toEqual([{ path: PLANS + "/shop/delete", body: { request_id: UUID, expected_version: 3, confirm: true } }]);
  await opened("bank");
  expect(screen.getByText("Version 5")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Confirm delete" })).toBeNull();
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
    ["drafts pending", [PLANS, pending, "Loading plans…"]],
    ["drafts failed", [PLANS, failed, unavailable]],
    ["empty drafts", [PLANS, () => Response.json({ format: 1, plans: [] }), "No plans yet."]],
    ["catalog summary pending", [summary, pending, "cart"]],
    ["catalog summary failed", [summary, failed, unavailable]],
    ["catalog search pending", [search, pending, "Loading catalog…"]],
    ["catalog search failed", [search, failed, unavailable]],
    ["catalog empty", [search, empty, "No catalog entries match."]],
    ["draft pending", [plan, pending, "Loading plan…"]],
    ["draft missing", [plan, () => Response.json({}, { status: 404 }), "Plan not found."]],
    ["draft loaded", [plan, () => Response.json(detail()), "Retry billing"]],
  ]);
  const [path, answer, message] = states.get(state)!;
  open(path === plan ? "&plan=shop" : "&view=catalog", { ["GET " + path]: answer });
  if (path !== PLANS) expect(await screen.findByRole("combobox", { name: "Eval plan" })).toBeVisible();
  if (path === PLANS || path === summary) expect(await screen.findByText("cart")).toBeVisible();
  expect(await screen.findByText(message)).toBeVisible();
  expect(loads()).toHaveLength(marks);
});

it("replaces a save receipt when the next live read reports a different library revision", async () => {
  const { routes } = open("&plan=shop", { ["POST " + SAVE]: () => Response.json(RECEIPT) });
  fireEvent.click(await screen.findByRole("button", { name: "Save to Evals" }));
  expect(await screen.findByTitle(RECEIPT.revision)).toBeVisible();
  const next = detail(3, SHOP, true);
  const revision = "b".repeat(64);
  next.plan.eval_artifact = { ...RECEIPT, revision };
  routes.set("GET /eval-planner/plans/shop", () => Response.json(next));
  refresh();
  expect(await screen.findByTitle(revision)).toBeVisible();
  expect(screen.queryByTitle(RECEIPT.revision)).toBeNull();
});

it("keeps the selected draft when a create reply arrives after a switch", { timeout: 2000 }, async () => {
  const reply = Promise.withResolvers<Response>();
  const { writes } = open("", { "POST /eval-planner/plans": () => reply.promise });
  fireEvent.click(await screen.findByRole("button", { name: "New plan" }));
  fireEvent.change(screen.getByLabelText("Plan name"), { target: { value: "Gift cards" } });
  press("Create plan");
  await waitFor(() => expect(writes).toHaveLength(1));
  fireEvent.change(screen.getByLabelText("Eval plan"), { target: { value: "bank" } });
  await opened("bank");
  reply.resolve(Response.json(detail(1, { id: "gift", name: "Gift cards" })));
  expect(await screen.findByRole("button", { name: "New plan" })).toBeVisible();
  expect(new URLSearchParams(location.search).get("plan")).toBe("bank");
});

it("keeps delete pinned through a live update, reloading before a fresh confirmation", async () => {
  const { writes, routes } = open("&plan=shop", {
    "POST /eval-planner/plans/shop/delete": () => Response.json({
      detail: { error: "newer_version", version: 4, summary: "Review version 4." },
    }, { status: 409 }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "Delete plan" }));
  routes.set("GET /eval-planner/plans/shop", () => Response.json(detail(4)));
  refresh();
  expect(await screen.findByText("Version 4")).toBeVisible();
  press("Confirm delete");
  expect(await screen.findByText("Review version 4.")).toBeVisible();
  expect(writes[0]?.body.expected_version).toBe(3);
  press("Reload plan");
  expect(await screen.findByRole("button", { name: "Delete plan" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Confirm delete" })).toBeNull();
});

it("lets the service judge long IDs and keeps the App Library usable after a list refusal", async () => {
  const id = "p".repeat(65);
  const { reads } = open("&plan=" + id, {
    ["GET " + PLANS + "/" + id]: () => Response.json({}, { status: 404 }),
    "GET /eval-planner/plans": () => Response.json({ detail: "List denied." }, { status: 403 }),
  });
  expect(await screen.findByText("Plan not found.")).toBeVisible();
  expect(reads).toContain(PLANS + "/" + id);
  expect(screen.getByText("List denied.")).toBeVisible();
  tab("App library");
  expect(await screen.findByText("cart")).toBeVisible();
});

it("leaves a deleted draft when its live 404 beats the confirmation reply", { timeout: 2000 }, async () => {
  const reply = Promise.withResolvers<Response>();
  const { routes, writes } = open("&plan=shop", { "POST /eval-planner/plans/shop/delete": () => reply.promise });
  fireEvent.click(await screen.findByRole("button", { name: "Delete plan" }));
  press("Confirm delete");
  await waitFor(() => expect(writes).toHaveLength(1));
  routes.set("GET /eval-planner/plans/shop", () => Response.json({}, { status: 404 }));
  refresh();
  expect(await screen.findByText("Plan not found.")).toBeVisible();
  await act(async () => reply.resolve(Response.json({ format: 1, deleted: "shop" })));
  await waitFor(() => expect(new URLSearchParams(location.search).get("plan")).toBe("bank"), { timeout: 400 });
});

it("does not send a second delete to another draft or navigate on the first reply", { timeout: 2000 }, async () => {
  const reply = Promise.withResolvers<Response>();
  const { writes } = open("&plan=shop", { "POST /eval-planner/plans/shop/delete": () => reply.promise });
  fireEvent.click(await screen.findByRole("button", { name: "Delete plan" }));
  press("Confirm delete");
  await waitFor(() => expect(writes).toHaveLength(1));
  fireEvent.change(screen.getByLabelText("Eval plan"), { target: { value: "bank" } });
  await opened("bank");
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
  expect(screen.queryByRole("button", { name: "Delete plan" })).toBeNull();
});

it("removes actions on a missing draft at delete time even without a live message", async () => {
  open("&plan=shop", {
    "POST /eval-planner/plans/shop/delete": () => Response.json({ detail: "Plan not found" }, { status: 404 }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "Delete plan" }));
  press("Confirm delete");
  expect(await screen.findByRole("alert")).toHaveTextContent("Plan not found.");
  expect(screen.queryByRole("button", { name: /Confirm delete|Retry/ })).toBeNull();
});

it("keeps a refused draft hidden when a save reply arrives late", { timeout: 2000 }, async () => {
  const reply = Promise.withResolvers<Response>();
  const { routes, client, writes } = open("&plan=shop", { ["POST " + SAVE]: () => reply.promise });
  fireEvent.click(await screen.findByRole("button", { name: "Save to Evals" }));
  await waitFor(() => expect(writes).toHaveLength(1));
  routes.set("GET /eval-planner/plans/shop", () => Response.json({ detail: "Read denied." }, { status: 403 }));
  refresh();
  expect(await screen.findByText("Read denied.")).toBeVisible();
  await act(async () => reply.resolve(Response.json(RECEIPT)));
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(screen.queryByText("Retry billing")).toBeNull();
  expect(screen.queryByRole("link", { name: /^Saved in Evals/ })).toBeNull();
  expect(screen.getByText("Read denied.")).toBeVisible();
});

it("checks availability once when opening and returning to the catalog", async () => {
  const { reads } = open("&view=catalog");
  expect(await screen.findByText("cart")).toBeVisible();
  tab("Scope & Situation");
  tab("App library");
  expect(await screen.findByText("cart")).toBeVisible();
  expect(reads.filter((path) => path === "/status")).toHaveLength(1);
});

it("keeps the catalog open with one Retry when a status refresh fails", async () => {
  const { client, routes } = open("&view=catalog");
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
  press("Save to Evals");
  expect(await screen.findByText("Plan not found.", {}, { timeout: 500 })).toBeVisible();
  await waitFor(() => expect(screen.queryByRole("option", { name: "Checkout" })).toBeNull());
  refresh();
  await failed.promise;
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(screen.getByRole("alert")).toHaveTextContent("Plan not found.");
  expect(screen.queryByText("Retry billing")).toBeNull();
  expect(screen.queryByRole("button", { name: /Retry|Save to Evals|Delete plan/ })).toBeNull();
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
  fireEvent.click(await screen.findByRole("button", { name: "Delete plan" }));
  routes.set("GET /eval-planner/plans/shop", () => {
    started.resolve();
    return reply.promise;
  });
  refresh();
  await started.promise;
  press("Confirm delete");
  expect(await screen.findByText("Plan not found.")).toBeVisible();
  await act(async () => reply.resolve(Response.json(detail())));
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(screen.queryByText("Retry billing")).toBeNull();
  expect(screen.getByRole("alert")).toHaveTextContent("Plan not found.");
  routes.delete("GET /eval-planner/plans/shop");
  refresh();
  expect(await screen.findByText("Retry billing")).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("recovers an uncertain create after cancel and reopen without duplicating the draft", async () => {
  const { routes, writes } = open("", {
    "POST /eval-planner/plans": () => new Response("?", { status: 200 }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "New plan" }));
  fireEvent.change(screen.getByLabelText("Plan name"), { target: { value: " Checkout " } });
  press("Create plan");
  expect(await screen.findByRole("alert")).toBeVisible();
  press("Cancel");
  expect(screen.queryByLabelText("Plan name")).toBeNull();
  routes.set("POST /eval-planner/plans", () => Response.json(detail(1)));
  press("New plan");
  fireEvent.change(screen.getByLabelText("Plan name"), { target: { value: "Checkout" } });
  press("Create plan");
  await opened("shop");
  expect(writes[0]?.body).toEqual({ request_id: UUID, name: "Checkout" });
  expect(writes[1]).toEqual(writes[0]);

  press("New plan");
  expect(screen.getByLabelText("Plan name")).toHaveValue("");
  fireEvent.change(screen.getByLabelText("Plan name"), { target: { value: "Checkout" } });
  const second = detail(1, { id: "second", name: "Checkout" });
  routes.set("POST /eval-planner/plans", () => Response.json(second));
  routes.set("GET /eval-planner/plans/second", () => Response.json(second));
  press("Create plan");
  await waitFor(() => expect(new URLSearchParams(location.search).get("plan")).toBe("second"));
  expect(writes[2]?.body.request_id).not.toBe(writes[1]?.body.request_id);
});

it("keeps an uncertain create separate from a different name and a refused request", async () => {
  const { routes, writes } = open("", {
    "POST /eval-planner/plans": () => Response.json({}, { status: 503 }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "New plan" }));
  const name = screen.getByLabelText("Plan name");
  fireEvent.change(name, { target: { value: "Checkout" } });
  press("Create plan");
  expect(await screen.findByRole("alert")).toHaveTextContent("Refinement is unavailable.");
  routes.set("POST /eval-planner/plans", () => Response.json({ detail: "Invalid name" }, { status: 422 }));
  fireEvent.change(name, { target: { value: "Other" } });
  press("Create plan");
  expect(await screen.findByText("Invalid name")).toBeVisible();
  expect(writes[1]?.body).toEqual({ request_id: UUID, name: "Other" });
  expect(writes[1]?.body.request_id).not.toBe(writes[0]?.body.request_id);
  routes.set("POST /eval-planner/plans", () => Response.json({ detail: "Refused again" }, { status: 422 }));
  press("Create plan");
  expect(await screen.findByText("Refused again")).toBeVisible();
  expect(writes[2]?.body.request_id).not.toBe(writes[1]?.body.request_id);
  routes.set("POST /eval-planner/plans", () => Response.json(detail(1)));
  fireEvent.change(name, { target: { value: "Checkout" } });
  press("Create plan");
  await opened("shop");
  expect(writes[3]).toEqual(writes[0]);
});

it("waits for the current filter when drafts arrive during a catalog search", { timeout: 2000 }, async () => {
  const list = Promise.withResolvers<Response>();
  const search = Promise.withResolvers<Response>();
  const { routes } = open("&view=catalog", { ["GET " + PLANS]: () => list.promise });
  expect(await screen.findByText("cart")).toBeVisible();
  routes.set("GET /eval-planner/catalog/search", () => search.promise);
  press("Simulation");
  expect(await screen.findByText("Updating catalog…")).toBeVisible();
  list.resolve(Response.json({ format: 1, plans: [] }));
  expect(await screen.findByText("No plans yet.")).toBeVisible();
  expect(loads()).toHaveLength(0);

  search.resolve(Response.json({
    format: 1, search: { offset: 0, limit: 60, has_more: false, total_matches: 0, items: [] },
  }));
  expect(await screen.findByText("No catalog entries match.")).toBeVisible();
  expect(loads()).toHaveLength(1);
});

it("marks retained catalog content when draft loading outlasts a failed refresh", { timeout: 2000 }, async () => {
  const list = Promise.withResolvers<Response>();
  const { routes, client } = open("&view=catalog", { ["GET " + PLANS]: () => list.promise });
  expect(await screen.findByText("cart")).toBeVisible();
  routes.set("GET /eval-planner/catalog/search", () => Response.json({}, { status: 503 }));
  await client.refetchQueries({ queryKey: ["eval-planner-catalog-search", USER] });
  expect(await screen.findByRole("alert")).toBeVisible();
  expect(loads()).toHaveLength(0);

  list.resolve(Response.json({ format: 1, plans: [] }));
  expect(await screen.findByText("No plans yet.")).toBeVisible();
  expect(screen.getByText("cart")).toBeVisible();
  expect(loads()).toHaveLength(1);
});

/** Answer with one owned workflow holding one recorded session. */
const TRACE_ROUTES = {
  "GET /api/ge/trace-folders": () => Response.json([
    { folder_id: WORKFLOW, owner_id: USER, name: "First workflow", created_at: "2027-01-01T00:00:00Z" },
  ]),
  "GET /eval-planner/traces": () => Response.json({ format: 1, sessions: [{ id: "trace-1", title: "First session" }] }),
};

it("adds a recorded session by button and applies its workflow and session together", async () => {
  const { writes } = open("&plan=shop&view=traces", {
    ...TRACE_ROUTES, ["POST " + PLANS + "/shop/scope"]: () => Response.json(detail(4)),
  });
  fireEvent.click(await screen.findByRole("button", { name: "Add session First session" }));
  expect(writes).toEqual([]);
  tab("Scope & Situation");
  expect(await within(screen.getByRole("region", { name: "Add to scope" })).findByText("First session")).toBeVisible();
  press("Apply scope");
  await waitFor(() => expect(writes).toEqual([{ path: PLANS + "/shop/scope", body: {
    request_id: UUID, expected_version: 3, workflow_id: WORKFLOW, session_id: "trace-1", auto_convert: true,
  } }]));
  expect(await screen.findByText("Version 4")).toBeVisible();
  expect(within(tray()).queryByText("First session")).toBeNull();
});

const SCOPE = PLANS + "/shop/scope";
const UPDATE = PLANS + "/shop/update";
const CONVERT = PLANS + "/shop/convert";
const APP_NODE = { kind: "mcp_server", label: "Slack", override: { match_name: "slack" }, user_locked: true, fidelity: "extended" };
const CATALOG = {
  counts: { total_indexed: 1 },
  scope: {
    presets: [
      { id: "pr_and_review", title: "Code review", summary: "", capabilities: ["core_code_and_board"], separate_migration_db: false },
      { id: "rex_delivery", title: "Rex Delivery", summary: "", capabilities: ["core_code_and_board", "ci_and_code_review"], separate_migration_db: true },
    ],
    tracks: [{ id: "core_code_and_board", title: "Core" }, { id: "ci_and_code_review", title: "CI" }],
  },
};
const APP_ROUTES = {
  "GET /eval-planner/catalog": () => Response.json({ format: 1, catalog: CATALOG }),
  "GET /eval-planner/catalog/search": () => Response.json({ format: 1, search: {
    offset: 0, limit: 60, has_more: false, total_matches: 2, items: [
      { id: "slack", name: "Slack", source: "mcp_servers", tier: "emulator" }, { id: "rex-gym", name: "Rex gym", source: "gym_template", tier: "gym_template" },
    ],
  } }),
};

/** A scoped draft as the service projects it, optionally holding added app components. */
function scoped(version = 3, apps: string[] = [], profile: Record<string, unknown> = {}) {
  const base = detail(version);
  /** One projected component with read-only fields beside its editable ones. */
  const row = (id: string, fields: object) => ({
    id, label: id, kind: "service", repo: "acme/shop", scope: "in_scope", fidelity: "extended", origin: "discovered", citations: [], override: {}, ...fields,
  });
  return { ...base, plan: { ...base.plan,
    graph: {
      nodes: [
        row("api", {}), row("pypi", { kind: "workflow_ci", scope: "out_of_scope", fidelity: "off" }), row("note", { kind: "human_note", repo: null }),
        ...apps.map((id) => row(id, { ...APP_NODE, origin: "user_manual", repo: null })),
      ],
      edges: [{ id: "pypi->api", source: "pypi", target: "api", kind: "triggers_workflow", origin: "discovered", citations: [] }],
    },
    scope_profile: { goal_text: "Retry billing", preset: "pr_and_review", capabilities: ["core_code_and_board"], trace: null, separate_migration_db: false, ...profile },
  } };
}

/** Open the draft above with the App Library and scope options loaded. */
function openScoped(view = "plan", answers: Parameters<typeof open>[1] = {}) {
  return open(`&plan=shop&view=${view}`, { ["GET " + PLANS + "/shop"]: () => Response.json(scoped()), ...APP_ROUTES, ...TRACE_ROUTES, ...answers });
}

/** A browser drag payload: readable types, and values set by the page that started it. */
function payload(data: Record<string, string> = {}) {
  const values = new Map(Object.entries(data));
  return {
    effectAllowed: "", dropEffect: "", get types() { return [...values.keys()]; },
    setData: (type: string, value: string) => void values.set(type, value), getData: (type: string) => values.get(type) ?? "",
  };
}

/** The tray every scope view shares. */
function tray() {
  return screen.getByRole("region", { name: "Add to scope" });
}

/** The ID this page gave the app in its first update. */
function sentApp(writes: { body: Record<string, unknown> }[]): string {
  return (writes[0].body.graph as { nodes: { id: string }[] }).nodes.at(-1)!.id;
}

it("drops a session with the same request its button sends", async () => {
  const { writes } = openScoped("traces", { ["POST " + SCOPE]: () => Response.json(scoped(4)) });
  const dataTransfer = payload();
  fireEvent.dragStart(await screen.findByTitle("Drag First session to scope"), { dataTransfer });
  expect(dataTransfer.types).toEqual(["application/x-ge-eval-planner-scope"]);
  expect([...dataTransfer.types.map(dataTransfer.getData)].join()).not.toContain("trace-1");
  expect(fireEvent.dragOver(tray(), { dataTransfer })).toBe(false);
  fireEvent.drop(tray(), { dataTransfer });
  expect(writes).toEqual([]);
  press("Apply scope");
  await waitFor(() => expect(writes.map(({ body }) => body)).toEqual([
    { request_id: UUID, expected_version: 3, workflow_id: WORKFLOW, session_id: "trace-1", auto_convert: true },
  ]));
});

it.each([
  ["text", { "text/plain": "First session" }],
  ["a file", { Files: "" }],
  ["a link", { "text/uri-list": "https://example.com" }],
  ["another window's drag", { "application/x-ge-eval-planner-scope": "d0896be1-748f-4882-97e0-81745d066a90" }],
])("ignores %s dropped while a session is being dragged", async (_case, data) => {
  openScoped("traces");
  fireEvent.dragStart(await screen.findByTitle("Drag First session to scope"), { dataTransfer: payload() });
  fireEvent.drop(tray(), { dataTransfer: payload(data as Record<string, string>) });
  expect(within(tray()).queryByText("First session")).toBeNull();
  expect(screen.getByRole("button", { name: "Apply scope" })).toBeDisabled();
});

it("refuses this page's own drag once it carries anything else", async () => {
  openScoped("traces");
  const dataTransfer = payload();
  fireEvent.dragStart(await screen.findByTitle("Drag First session to scope"), { dataTransfer });
  dataTransfer.setData("text/plain", "First session");
  expect(fireEvent.dragOver(tray(), { dataTransfer })).toBe(true);
  fireEvent.drop(tray(), { dataTransfer });
  expect(within(tray()).queryByText("First session")).toBeNull();
});

it("ignores a drop after the draft version changed under the drag", async () => {
  const { routes } = openScoped("traces");
  const dataTransfer = payload();
  fireEvent.dragStart(await screen.findByTitle("Drag First session to scope"), { dataTransfer });
  routes.set("GET " + PLANS + "/shop", () => Response.json(scoped(4, [], { trace: { id: "trace-0", title: "Old session", cues: [] } })));
  refresh();
  expect(await within(tray()).findByText("Old session")).toBeVisible();
  fireEvent.drop(tray(), { dataTransfer });
  expect(within(tray()).queryByText("First session")).toBeNull();
});

it("ends a drag whose row left the page", async () => {
  openScoped("traces");
  const dataTransfer = payload();
  fireEvent.dragStart(await screen.findByTitle("Drag First session to scope"), { dataTransfer });
  tab("Convert & Gaps");
  fireEvent.drop(tray(), { dataTransfer });
  expect(within(tray()).queryByText("First session")).toBeNull();
});

it("saves a new app beside every stored component before scoping the version that save returned", async () => {
  const { writes, routes } = openScoped("catalog", { ["POST " + SCOPE]: () => Response.json(scoped(5)) });
  expect(await screen.findByText("rex-gym")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Add to plan Rex gym" })).toBeNull();
  routes.set("POST " + UPDATE, () => Response.json(scoped(4, [sentApp(writes)])));
  press("Add to plan Slack");
  press("Add to plan Slack");
  expect(within(tray()).getByText("Slack is already in this draft.")).toBeVisible();
  press("Apply scope");
  await waitFor(() => expect(writes).toHaveLength(2));
  expect(writes).toEqual([
    { path: UPDATE, body: { request_id: UUID, expected_version: 3, graph: {
      nodes: [{ id: "api" }, { id: "pypi" }, { id: "note" }, { id: expect.stringMatching(/^manual-[0-9a-f-]{36}$/), ...APP_NODE }],
      edges: [{ id: "pypi->api", source: "pypi", target: "api" }],
    } } },
    { path: SCOPE, body: { request_id: UUID, expected_version: 4, auto_convert: true } },
  ]);
  expect(writes[0].body.request_id).not.toBe(writes[1].body.request_id);
  expect(await within(tray()).findByText("Scope applied.")).toBeVisible();
});

it("retries only the scope after its components were saved", async () => {
  const { writes, routes } = openScoped("catalog", { ["POST " + SCOPE]: () => Response.json({ detail: "Choose another goal." }, { status: 422 }) });
  fireEvent.click(await screen.findByRole("button", { name: "Add to plan Slack" }));
  routes.set("POST " + UPDATE, () => {
    const saved = scoped(4, [sentApp(writes)]);
    routes.set("GET " + PLANS + "/shop", () => Response.json(saved));
    return Response.json(saved);
  });
  press("Apply scope");
  expect(await screen.findByText("Components saved. Scope still needs applying.")).toBeVisible();
  expect(screen.getByText("Choose another goal.")).toBeVisible();
  routes.set("POST " + SCOPE, () => Response.json(scoped(5, ["manual"])));
  press("Apply scope");
  await waitFor(() => expect(writes).toHaveLength(3));
  expect(writes.map(({ path }) => path)).toEqual([UPDATE, SCOPE, SCOPE]);
  expect(writes[2].body).toEqual({ request_id: UUID, expected_version: 4, auto_convert: true });
  await waitFor(() => expect(screen.queryByText("Components saved. Scope still needs applying.")).toBeNull());
});

it("does not scope when the component save answers with a later version", async () => {
  const { writes, routes } = openScoped("catalog");
  fireEvent.click(await screen.findByRole("button", { name: "Add to plan Slack" }));
  routes.set("POST " + UPDATE, () => Response.json(scoped(6, [sentApp(writes)])));
  press("Apply scope");
  expect(await screen.findByText("This draft changed while it was being saved. Reload it to review your changes.")).toBeVisible();
  expect(writes.map(({ path }) => path)).toEqual([UPDATE]);
});

it("keeps the edits on a newer version and sends them as a new request after Reload latest", async () => {
  const { writes, routes } = openScoped("plan", { ["POST " + SCOPE]: () => {
    routes.set("GET " + PLANS + "/shop", () => Response.json(scoped(7)));
    return Response.json({ detail: { error: "newer_version", summary: "Newer", version: 7 } }, { status: 409 });
  } });
  fireEvent.change(await screen.findByLabelText("Goal"), { target: { value: "Refund twice" } });
  press("Apply scope");
  expect(await screen.findByText("This draft has a newer version. Reload it to review your changes.")).toBeVisible();
  expect(screen.getByLabelText("Goal")).toHaveValue("Refund twice");
  expect(await screen.findByText("Version 7")).toBeVisible();
  expect(screen.getByRole("button", { name: "Apply scope" })).toBeDisabled();
  routes.set("POST " + SCOPE, () => Response.json(scoped(8, [], { goal_text: "Refund twice" })));
  press("Reload latest");
  await waitFor(() => expect(screen.getByRole("button", { name: "Apply scope" })).toBeEnabled());
  press("Apply scope");
  await waitFor(() => expect(writes).toHaveLength(2));
  expect(writes[1].body).toEqual({ request_id: UUID, expected_version: 7, goal_text: "Refund twice", auto_convert: true });
  expect(writes[1].body.request_id).not.toBe(writes[0].body.request_id);
});

it("marks edits stale on a live version instead of advancing them", async () => {
  const { routes, writes } = openScoped();
  fireEvent.change(await screen.findByLabelText("Goal"), { target: { value: "Refund twice" } });
  routes.set("GET " + PLANS + "/shop", () => Response.json(scoped(4)));
  refresh();
  expect(await screen.findByText("This draft has a newer version than your changes.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Apply scope" })).toBeDisabled();
  expect(screen.getByLabelText("Goal")).toHaveValue("Refund twice");
  expect(writes).toEqual([]);
});

it.each([503, 200])("replays the exact scope after an unanswered HTTP %i, and not after an edit", async (status) => {
  const { writes } = openScoped("plan", { ["POST " + SCOPE]: () => new Response("?", { status }) });
  fireEvent.change(await screen.findByLabelText("Goal"), { target: { value: "Refund twice" } });
  press("Apply scope");
  fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
  await waitFor(() => expect(writes).toHaveLength(2));
  expect(writes[1]).toEqual(writes[0]);
  await screen.findByRole("button", { name: "Retry" });
  fireEvent.change(screen.getByLabelText("Goal"), { target: { value: "Refund once" } });
  press("Apply scope");
  await waitFor(() => expect(writes).toHaveLength(3));
  expect(writes[2].body).toMatchObject({ goal_text: "Refund once" });
  expect(writes[2].body.request_id).not.toBe(writes[0].body.request_id);
});

it("holds one write per draft across scope, save, delete and recompute", async () => {
  let answer!: (response: Response) => void;
  const { writes } = openScoped("plan", { ["POST " + SCOPE]: () => new Promise((done) => { answer = done; }) });
  fireEvent.change(await screen.findByLabelText("Goal"), { target: { value: "Refund twice" } });
  const apply = screen.getByRole("button", { name: "Apply scope" });
  act(() => { apply.click(); apply.click(); });
  expect(await screen.findByText("Applying scope…")).toBeVisible();
  for (const name of ["Apply scope", "Save to Evals", "Delete plan"]) expect(screen.getByRole("button", { name })).toBeDisabled();
  tab("Convert & Gaps");
  expect(screen.getByRole("button", { name: "Recompute conversion" })).toBeDisabled();
  expect(writes).toHaveLength(1);
  await act(async () => answer(Response.json(scoped(4))));
  await waitFor(() => expect(screen.getByRole("button", { name: "Recompute conversion" })).toBeEnabled());
});

it("sends one situation at a time and never the saved one", async () => {
  const { writes } = openScoped("plan", { ["POST " + SCOPE]: () => Response.json({ detail: "No." }, { status: 422 }) });
  const situation = await screen.findByLabelText("Situation");
  await screen.findByRole("option", { name: "Keep current (Code review)" });
  /** Apply the form and return the fields beside the press itself. */
  async function applied(count: number) {
    press("Apply scope");
    await waitFor(() => expect(writes).toHaveLength(count));
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply scope" })).toBeEnabled());
    const own = ["request_id", "expected_version", "auto_convert"];
    return Object.fromEntries(Object.entries(writes[count - 1].body).filter(([field]) => !own.includes(field)));
  }
  fireEvent.change(situation, { target: { value: "rex_delivery" } });
  expect(screen.getByLabelText("Separate migration database")).toBeChecked();
  expect(await applied(1)).toEqual({ preset: "rex_delivery" });
  fireEvent.change(situation, { target: { value: "custom" } });
  fireEvent.click(screen.getByLabelText("Core"));
  expect(await applied(2)).toEqual({ capabilities: ["ci_and_code_review"] });
  fireEvent.change(situation, { target: { value: "" } });
  fireEvent.change(screen.getByLabelText("Goal"), { target: { value: "Refund twice" } });
  expect(screen.getByRole("option", { name: "Infer from goal and session" })).toBeInTheDocument();
  fireEvent.click(screen.getByLabelText("Separate migration database"));
  fireEvent.click(screen.getByLabelText("Reset pinned components"));
  expect(await applied(3)).toEqual({ goal_text: "Refund twice", separate_migration_db: true, reset_locks: true });
});

it("scopes stored components without resending the graph and leaves notes alone", async () => {
  const { writes } = openScoped("plan", { ["POST " + SCOPE]: () => Response.json(scoped(4)) });
  fireEvent.change(await screen.findByLabelText("Scope for api"), { target: { value: "simplified" } });
  expect(screen.queryByLabelText("Scope for note")).toBeNull();
  expect(screen.queryByRole("button", { name: "Add api" })).toBeNull();
  press("Add pypi");
  expect(within(tray()).getByText("2 unapplied")).toBeVisible();
  press("Apply scope");
  await waitFor(() => expect(writes).toEqual([{ path: SCOPE, body: {
    request_id: UUID, expected_version: 3, node_overrides: { api: "simplified", pypi: "in_scope" }, auto_convert: true,
  } }]));
});

it("clears, restores and replaces the saved session", async () => {
  const { writes } = openScoped("traces", {
    ["GET " + PLANS + "/shop"]: () => Response.json(scoped(3, [], { trace: { id: "trace-0", title: "Old session", cues: [] } })),
    ["POST " + SCOPE]: () => Response.json({ detail: "No." }, { status: 422 }),
  });
  await screen.findByRole("button", { name: "Add session First session" });
  press("Remove Old session");
  expect(tray()).toHaveFocus();
  press("Restore Old session");
  expect(screen.getByRole("button", { name: "Apply scope" })).toBeDisabled();
  press("Remove Old session");
  press("Apply scope");
  await waitFor(() => expect(writes).toHaveLength(1));
  expect(writes[0].body).toEqual({ request_id: UUID, expected_version: 3, session_id: null, auto_convert: true });
  await waitFor(() => expect(screen.getByRole("button", { name: "Add session First session" })).toBeEnabled());
  press("Add session First session");
  expect(within(tray()).getByText("Replaces Old session")).toBeVisible();
  press("Remove First session");
  expect(within(tray()).getByText("Saved session")).toBeVisible();
});

it("keeps each draft's unapplied changes while another is open", async () => {
  openScoped();
  fireEvent.change(await screen.findByLabelText("Goal"), { target: { value: "Refund twice" } });
  fireEvent.change(screen.getByLabelText("Eval plan"), { target: { value: "bank" } });
  await opened("bank");
  expect(screen.getByLabelText("Goal")).toHaveValue("Retry billing");
  expect(screen.queryByText("1 unapplied")).toBeNull();
  fireEvent.change(screen.getByLabelText("Eval plan"), { target: { value: "shop" } });
  expect(await screen.findByDisplayValue("Refund twice")).toBeVisible();
  press("Discard");
  expect(screen.getByLabelText("Goal")).toHaveValue("Retry billing");
});

it("recomputes the saved version and waits for unapplied scope changes", async () => {
  const { writes, routes } = openScoped("convert", { ["POST " + CONVERT]: () => new Response("?", { status: 503 }) });
  fireEvent.click(await screen.findByRole("button", { name: "Recompute conversion" }));
  expect(await screen.findByText("Refinement is unavailable. Try again later.")).toBeVisible();
  routes.set("POST " + CONVERT, () => Response.json(scoped(4)));
  press("Recompute conversion");
  await waitFor(() => expect(writes).toHaveLength(2));
  expect(writes[0]).toEqual({ path: CONVERT, body: { request_id: UUID, expected_version: 3 } });
  expect(writes[1]).toEqual(writes[0]);
  await waitFor(() => expect(screen.queryByText("Refinement is unavailable. Try again later.")).toBeNull());
  tab("Scope & Situation");
  expect(await screen.findByText("Version 4")).toBeVisible();
  fireEvent.change(screen.getByLabelText("Scope for api"), { target: { value: "off" } });
  tab("Convert & Gaps");
  expect(screen.getByRole("button", { name: "Recompute conversion" })).toBeDisabled();
});

it("opens the seed capture brief from Seeds and the default brief from Previews", async () => {
  const { writes } = openScoped("seeds");
  fireEvent.click(await screen.findByRole("button", { name: "Open seed brief" }));
  await waitFor(() => expect(writes).toEqual([{ path: PLANS + "/shop/brief", body: { stage: "seed_capture" } }]));
  expect(location.search).toContain("plan=shop&view=export");
  tab("Scope & Situation");
  tab("Rehearse & Export");
  await waitFor(() => expect(writes.at(-1)?.body).toEqual({ stage: "scaffold_gaps" }));
});

it("explains a missing session while keeping the draft and its edits", async () => {
  openScoped("traces", { ["POST " + SCOPE]: () => Response.json({ detail: "Workflow not found" }, { status: 404 }) });
  fireEvent.click(await screen.findByRole("button", { name: "Add session First session" }));
  press("Apply scope");
  expect(await screen.findByText("This session or its workflow is no longer available. Choose another session.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Remove First session" })).toBeVisible();
});

it("keeps a newer live version when an older scope receipt arrives after it", async () => {
  let answer!: (response: Response) => void;
  const { routes } = openScoped("plan", { ["POST " + SCOPE]: () => new Promise((done) => { answer = done; }) });
  fireEvent.change(await screen.findByLabelText("Goal"), { target: { value: "Refund twice" } });
  press("Apply scope");
  await screen.findByText("Applying scope…");
  routes.set("GET " + PLANS + "/shop", () => Response.json(scoped(6)));
  refresh();
  expect(await screen.findByText("Version 6")).toBeVisible();
  await act(async () => answer(Response.json(scoped(4))));
  expect(await screen.findByText("Scope applied.")).toBeVisible();
  expect(screen.getByText("Version 6")).toBeVisible();
});

it("stops saying the scope was applied once the owner changes it again", async () => {
  openScoped("plan", { ["POST " + SCOPE]: () => Response.json(scoped(4)) });
  fireEvent.change(await screen.findByLabelText("Scope for api"), { target: { value: "off" } });
  press("Apply scope");
  await within(tray()).findByText("Scope applied.");
  fireEvent.change(screen.getByLabelText("Scope for api"), { target: { value: "simplified" } });
  expect(within(tray()).getByText("1 unapplied")).toBeVisible();
  expect(within(tray()).queryByText("Scope applied.")).toBeNull();
});

it("forgets an unanswered recompute once a later write moves the draft on", async () => {
  const { writes } = openScoped("convert", {
    ["POST " + CONVERT]: () => Response.json({}, { status: 503 }),
    ["POST " + SCOPE]: () => Response.json(scoped(4)),
  });
  fireEvent.click(await screen.findByRole("button", { name: "Recompute conversion" }));
  expect(await screen.findByText("Refinement is unavailable. Try again later.")).toBeVisible();
  tab("Scope & Situation");
  fireEvent.change(await screen.findByLabelText("Goal"), { target: { value: "Refund twice" } });
  press("Apply scope");
  await within(tray()).findByText("Scope applied.");
  tab("Convert & Gaps");
  expect(screen.queryByText("Refinement is unavailable. Try again later.")).toBeNull();
  press("Recompute conversion");
  await waitFor(() => expect(writes).toHaveLength(3));
  expect(writes[2].body).toEqual({ request_id: UUID, expected_version: 4 });
  expect(writes[2].body.request_id).not.toBe(writes[0].body.request_id);
});

it("keeps a refused recompute on screen after the newer version is read", async () => {
  const { routes } = openScoped("convert", { ["POST " + CONVERT]: () => {
    routes.set("GET " + PLANS + "/shop", () => Response.json(scoped(5)));
    return Response.json({ detail: { error: "newer_version", summary: "", version: 5 } }, { status: 409 });
  } });
  fireEvent.click(await screen.findByRole("button", { name: "Recompute conversion" }));
  expect(await screen.findByText("This draft has a newer version. Reload it to review your changes.")).toBeVisible();
  tab("Scope & Situation");
  expect(await screen.findByText("Version 5")).toBeVisible();
  tab("Convert & Gaps");
  press("Reload latest");
  await waitFor(() => expect(screen.queryByText("This draft has a newer version. Reload it to review your changes.")).toBeNull());
});

it("lists and undoes a choice made for an app that is not saved yet", async () => {
  openScoped("catalog");
  fireEvent.click(await screen.findByRole("button", { name: "Add to plan Slack" }));
  tab("Scope & Situation");
  fireEvent.change(await screen.findByLabelText("Scope for Slack"), { target: { value: "simplified" } });
  expect(within(tray()).getByText("2 unapplied")).toBeVisible();
  expect(within(tray()).getByText("Simplified")).toBeVisible();
  press("Undo Slack");
  expect(within(tray()).getByText("1 unapplied")).toBeVisible();
  expect(screen.getByLabelText("Scope for Slack")).toHaveValue("");
  expect(screen.getByRole("button", { name: "Remove Slack" })).toBeVisible();
});

it("lists every counted change in the tray outside Plan and takes each one back", async () => {
  openScoped("plan");
  fireEvent.change(await screen.findByLabelText("Goal"), { target: { value: "Refund twice" } });
  await screen.findByRole("option", { name: "Custom tracks" });
  fireEvent.change(screen.getByLabelText("Situation"), { target: { value: "custom" } });
  fireEvent.click(screen.getByLabelText("Separate migration database"));
  fireEvent.click(screen.getByLabelText("Reset pinned components"));
  tab("App library");
  for (const [index, name] of ["Goal", "Custom tracks", "Separate migration database", "Reset pinned components"].entries()) {
    expect(within(tray()).getByText(`${4 - index} unapplied`)).toBeVisible();
    press(`Undo ${name}`);
  }
  expect(within(tray()).queryByText(/unapplied/)).toBeNull();
  tab("Scope & Situation");
  fireEvent.change(await screen.findByLabelText("Situation"), { target: { value: "rex_delivery" } });
  press("Undo Situation");
  expect(screen.getByLabelText("Situation")).toHaveValue("");
});

it("keeps a draft's edits when another draft is opened while Reload latest is reading", async () => {
  const { routes } = openScoped();
  fireEvent.change(await screen.findByLabelText("Eval plan"), { target: { value: "bank" } });
  await opened("bank");
  fireEvent.change(screen.getByLabelText("Eval plan"), { target: { value: "shop" } });
  fireEvent.change(await screen.findByLabelText("Scope for pypi"), { target: { value: "simplified" } });
  routes.set("GET " + PLANS + "/shop", () => Response.json(scoped(4)));
  refresh();
  await screen.findByRole("button", { name: "Reload latest" });
  routes.set("GET " + PLANS + "/shop", () => new Promise(() => undefined));
  press("Reload latest");
  fireEvent.change(screen.getByLabelText("Eval plan"), { target: { value: "bank" } });
  await opened("bank");
  routes.set("GET " + PLANS + "/shop", () => Response.json(scoped(4)));
  fireEvent.change(screen.getByLabelText("Eval plan"), { target: { value: "shop" } });
  expect(await screen.findByRole("button", { name: "Undo pypi" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Reload latest" })).toBeVisible();
});

it("offers Retry alone after a lost reply, even when the draft it reads back has moved or cannot take apps", async () => {
  const { writes, routes } = openScoped("catalog", { ["POST " + UPDATE]: () => {
    const moved = scoped(4);
    routes.set("GET " + PLANS + "/shop", () => Response.json({ ...moved, plan: { ...moved.plan, graph: {
      ...moved.plan.graph, edges: [{ id: "x", source: "api", target: "gone" }],
    } } }));
    return new Response("?", { status: 503 });
  } });
  fireEvent.click(await screen.findByRole("button", { name: "Add to plan Slack" }));
  press("Apply scope");
  await screen.findByRole("button", { name: "Retry" });
  tab("Scope & Situation");
  expect(await screen.findByText("Version 4")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Reload latest" })).toBeNull();
  expect(within(tray()).queryByText(/no usable ID/)).toBeNull();
  press("Retry");
  await waitFor(() => expect(writes).toHaveLength(2));
  expect(writes[1]).toEqual(writes[0]);
});

it("recovers each draft's unanswered recompute after another draft was recomputed", async () => {
  const lost = () => Response.json({}, { status: 503 });
  const { writes } = openScoped("convert", { ["POST " + CONVERT]: lost, [`POST ${PLANS}/bank/convert`]: lost });
  const draft = await screen.findByLabelText("Eval plan");
  const failure = "Refinement is unavailable. Try again later.";
  fireEvent.click(await screen.findByRole("button", { name: "Recompute conversion" }));
  expect(await screen.findByText(failure)).toBeVisible();
  fireEvent.change(draft, { target: { value: "bank" } });
  await opened("bank");
  expect(screen.queryByText(failure)).toBeNull();
  press("Recompute conversion");
  expect(await screen.findByText(failure)).toBeVisible();
  fireEvent.change(draft, { target: { value: "shop" } });
  await opened("shop");
  expect(screen.getByText(failure)).toBeVisible();
  press("Recompute conversion");
  await waitFor(() => expect(writes).toHaveLength(3));
  expect(writes[2]).toEqual(writes[0]);
});

it("opens the seed brief for its own draft only and carries a chosen stage across drafts", async () => {
  const { writes } = openScoped("seeds");
  const briefs = () => writes.filter(({ path }) => path.endsWith("/brief")).map(({ path, body }) => [path.split("/").at(-2), body.stage]);
  // A draft read before stays on screen through a switch, so Previews is not rebuilt by a loading state.
  fireEvent.change(await screen.findByLabelText("Eval plan"), { target: { value: "bank" } });
  await screen.findByText("Refunds collector");
  fireEvent.change(screen.getByLabelText("Eval plan"), { target: { value: "shop" } });
  fireEvent.click(await screen.findByRole("button", { name: "Open seed brief" }));
  await waitFor(() => expect(briefs()).toEqual([["shop", "seed_capture"]]));
  fireEvent.change(screen.getByLabelText("Eval plan"), { target: { value: "bank" } });
  await waitFor(() => expect(briefs().slice(1)).toEqual([["bank", "scaffold_gaps"]]));
  tab("Scope & Situation");
  tab("Rehearse & Export");
  press("deep scan");
  await waitFor(() => expect(briefs().at(-1)).toEqual(["bank", "deep_scan"]));
  fireEvent.change(screen.getByLabelText("Eval plan"), { target: { value: "shop" } });
  await waitFor(() => expect(briefs().at(-1)).toEqual(["shop", "deep_scan"]));
});

it("keeps the conflict and the edits when Reload latest cannot read the draft", async () => {
  const { routes, reads } = openScoped("plan", { ["POST " + SCOPE]: () => {
    routes.set("GET " + PLANS + "/shop", () => Response.json({}, { status: 503 }));
    return Response.json({ detail: { error: "newer_version", summary: "", version: 4 } }, { status: 409 });
  } });
  const conflict = "This draft has a newer version. Reload it to review your changes.";
  fireEvent.change(await screen.findByLabelText("Goal"), { target: { value: "Refund twice" } });
  press("Apply scope");
  expect(await screen.findByText(conflict)).toBeVisible();
  await screen.findByText("Refinement is unavailable. Try again later.");
  const before = reads.length;
  await act(async () => press("Reload latest"));
  await waitFor(() => expect(reads.length).toBeGreaterThan(before));
  await screen.findByText("Refinement is unavailable. Try again later.");
  expect(within(tray()).getByText(conflict)).toBeVisible();
  routes.set("GET " + PLANS + "/shop", () => Response.json(scoped(4)));
  press("Reload latest");
  await waitFor(() => expect(within(tray()).queryByText(conflict)).toBeNull());
  expect(screen.getByLabelText("Goal")).toHaveValue("Refund twice");
});

it.each([
  ["save", "Save to Evals", "Reload plan", SAVE],
  ["recompute", "Recompute conversion", "Reload latest", CONVERT],
])("keeps a refused %s when another draft is opened while its reload is reading", async (_case, action, reload, path) => {
  const { routes } = openScoped(path === SAVE ? "plan" : "convert", {
    ["POST " + path]: () => Response.json({ detail: { error: "newer_version", summary: "", version: 3 } }, { status: 409 }),
  });
  const draft = await screen.findByLabelText("Eval plan");
  fireEvent.change(draft, { target: { value: "bank" } });
  await opened("bank");
  fireEvent.change(draft, { target: { value: "shop" } });
  fireEvent.click(await screen.findByRole("button", { name: action }));
  await screen.findByRole("button", { name: reload });
  routes.set("GET " + PLANS + "/shop", () => new Promise(() => undefined));
  press(reload);
  fireEvent.change(draft, { target: { value: "bank" } });
  await opened("bank");
  await act(async () => undefined);
  routes.set("GET " + PLANS + "/shop", () => Response.json(scoped(3)));
  fireEvent.change(draft, { target: { value: "shop" } });
  expect(await screen.findByRole("button", { name: reload })).toBeVisible();
  press(reload);
  await waitFor(() => expect(screen.queryByRole("button", { name: reload })).toBeNull());
  expect(screen.getByRole("button", { name: action })).toBeEnabled();
});

/** The draft after someone else saved Slack under their own component ID. */
function slackSaved(fields: object = {}) {
  const base = scoped(4, ["svc-slack"]);
  const nodes = base.plan.graph.nodes.map((node) => node.id === "svc-slack" ? { ...node, label: "Saved Slack", ...fields } : node);
  return { ...base, plan: { ...base.plan, graph: { ...base.plan.graph, nodes } } };
}

it("keeps an added app in scope when someone else saved it left out", async () => {
  const { routes, writes } = openScoped("catalog", { ["POST " + SCOPE]: () => Response.json(scoped(5, ["svc-slack"])) });
  fireEvent.click(await screen.findByRole("button", { name: "Add to plan Slack" }));
  tab("Scope & Situation");
  routes.set("GET " + PLANS + "/shop", () => Response.json(slackSaved({ scope: "out_of_scope", fidelity: "off" })));
  refresh();
  await screen.findByLabelText("Scope for Saved Slack");
  press("Reload latest");
  await waitFor(() => expect(screen.queryByLabelText("Scope for Slack")).toBeNull());
  press("Apply scope");
  await waitFor(() => expect(writes).toEqual([{ path: SCOPE, body: {
    request_id: UUID, expected_version: 4, node_overrides: { "svc-slack": "in_scope" }, auto_convert: true,
  } }]));
});

it("lets the owner discard a scope that is still due and then recompute", async () => {
  const { writes } = openScoped("catalog", {
    ["POST " + UPDATE]: () => Response.json(scoped(4, [sentApp(writes)])),
    ["POST " + SCOPE]: () => Response.json({ detail: "Scope refused." }, { status: 422 }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "Add to plan Slack" }));
  press("Apply scope");
  expect(await screen.findByText("Components saved. Scope still needs applying.")).toBeVisible();
  tab("Convert & Gaps");
  expect(await screen.findByRole("button", { name: "Recompute conversion" })).toBeDisabled();
  press("Discard");
  expect(screen.queryByText("Components saved. Scope still needs applying.")).toBeNull();
  expect(screen.getByRole("button", { name: "Recompute conversion" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Apply scope" })).toBeDisabled();
});

/** Hold each later draft read until the test lets it answer. */
function holdReads(routes: ReturnType<typeof open>["routes"], version: number) {
  const waiting: (() => void)[] = [];
  routes.set("GET " + PLANS + "/shop", () => new Promise((done) => waiting.push(() => done(Response.json(scoped(version))))));
  return waiting;
}

it.each([
  ["recompute", CONVERT, "convert", "Recompute conversion"],
  ["scope change", SCOPE, "plan", "Apply scope"],
])("starts no %s while Reload latest is reading, and keeps the conflict on screen", async (_case, path, view, action) => {
  const { routes, writes } = openScoped(view, {
    ["POST " + path]: () => Response.json({ detail: { error: "newer_version", summary: "", version: 3 } }, { status: 409 }),
  });
  const conflict = "This draft has a newer version. Reload it to review your changes.";
  if (path === SCOPE) fireEvent.change(await screen.findByLabelText("Goal"), { target: { value: "Refund twice" } });
  fireEvent.click(await screen.findByRole("button", { name: action }));
  await screen.findByText(conflict);
  await waitFor(() => expect(screen.getByRole("button", { name: action })).toBeEnabled());
  const waiting = holdReads(routes, 3);
  press("Reload latest");
  await waitFor(() => expect(waiting).toHaveLength(1));
  press(action);
  expect(screen.getByText(conflict)).toBeVisible();
  await act(async () => waiting[0]());
  await waitFor(() => expect(screen.queryByText(conflict)).toBeNull());
  expect(writes).toHaveLength(1);
  press(action);
  await waitFor(() => expect(writes).toHaveLength(2));
});

it("reads the draft again when a receipt cancelled a read of a newer version", async () => {
  let answer: (value: Response) => void = () => undefined;
  const { routes } = openScoped("plan", { ["POST " + SCOPE]: () => new Promise((done) => { answer = done; }) });
  fireEvent.change(await screen.findByLabelText("Goal"), { target: { value: "Refund twice" } });
  press("Apply scope");
  const waiting = holdReads(routes, 5);
  refresh();
  await waitFor(() => expect(waiting).toHaveLength(1));
  await act(async () => answer(Response.json(scoped(4))));
  expect(await screen.findByText("Version 4")).toBeVisible();
  await waitFor(() => expect(waiting).toHaveLength(2));
  await act(async () => waiting[1]());
  expect(await screen.findByText("Version 5")).toBeVisible();
});

it("says where each item can be added while the tray is empty", async () => {
  openScoped("convert");
  expect(await within(await screen.findByRole("region", { name: "Add to scope" })).findByText(
    "Add apps in App Library, sessions in Traces and components in Plan.",
  )).toBeVisible();
});

it("infers the tracks again from the saved goal, and can take that back", async () => {
  const { writes } = openScoped("plan", { ["POST " + SCOPE]: () => Response.json(scoped(4)) });
  const situation = await screen.findByLabelText("Situation");
  fireEvent.change(situation, { target: { value: "infer" } });
  expect(situation).toHaveDisplayValue("Infer from goal and session");
  press("Undo Situation");
  expect(situation).toHaveDisplayValue(/^Keep current/);
  expect(within(tray()).getByRole("button", { name: "Apply scope" })).toBeDisabled();
  fireEvent.change(situation, { target: { value: "infer" } });
  press("Apply scope");
  await waitFor(() => expect(writes.map(({ body }) => body)).toEqual([
    { request_id: UUID, expected_version: 3, goal_text: "Retry billing", auto_convert: true },
  ]));
});

it("infers from the goal that Reload latest read, not the one it replaced", async () => {
  const { routes, writes } = openScoped("plan", { ["POST " + SCOPE]: () => Response.json(scoped(5)) });
  fireEvent.change(await screen.findByLabelText("Situation"), { target: { value: "infer" } });
  routes.set("GET " + PLANS + "/shop", () => Response.json(scoped(4, [], { goal_text: "Refund twice" })));
  refresh();
  await screen.findByText("This draft has a newer version than your changes.");
  press("Reload latest");
  await waitFor(() => expect(screen.getByRole("button", { name: "Apply scope" })).toBeEnabled());
  press("Apply scope");
  await waitFor(() => expect(writes.map(({ body }) => body)).toEqual([
    { request_id: UUID, expected_version: 4, goal_text: "Refund twice", auto_convert: true },
  ]));
});

it("offers to infer again only while a saved goal is unchanged", async () => {
  openScoped();
  const situation = await screen.findByLabelText("Situation");
  const goal = screen.getByLabelText("Goal");
  fireEvent.change(situation, { target: { value: "infer" } });
  expect(within(tray()).getByRole("button", { name: "Undo Situation" })).toBeVisible();
  fireEvent.change(goal, { target: { value: "" } });
  expect([...(situation as HTMLSelectElement).options].map(({ value }) => value)).not.toContain("infer");
  expect(within(tray()).queryByRole("button", { name: "Undo Situation" })).toBeNull();
  fireEvent.change(goal, { target: { value: "Retry billing" } });
  expect(situation).toHaveDisplayValue(/^Keep current/);
});

it("says that removing the session resets inferred tracks when no goal is saved", async () => {
  const profile = { goal_text: "", preset: "trace_or_goal", trace: { id: "trace-0", title: "Old session", cues: [] } };
  const catalog = { ...CATALOG, scope: { ...CATALOG.scope, presets: [
    ...CATALOG.scope.presets, { id: "smart_default", title: "Smart Default", summary: "", capabilities: [], separate_migration_db: false },
  ] } };
  openScoped("plan", {
    ["GET " + PLANS + "/shop"]: () => Response.json(scoped(3, [], profile)),
    "GET /eval-planner/catalog": () => Response.json({ format: 1, catalog }),
  });
  const situation = await screen.findByLabelText("Situation");
  await waitFor(() => expect(situation).toHaveDisplayValue("Keep current (From goal and session)"));
  press("Remove Old session");
  expect(situation).toHaveDisplayValue("Reset to Smart Default");
  fireEvent.change(screen.getByLabelText("Goal"), { target: { value: "Refund twice" } });
  expect(situation).toHaveDisplayValue("Infer from goal and session");
});

it("keeps a chosen situation when the session is removed", async () => {
  openScoped("plan", { ["GET " + PLANS + "/shop"]: () => Response.json(
    scoped(3, [], { goal_text: "", preset: "rex_delivery", trace: { id: "trace-0", title: "Old session", cues: [] } }),
  ) });
  await screen.findByRole("button", { name: "Remove Old session" });
  press("Remove Old session");
  await waitFor(() => expect(screen.getByLabelText("Situation")).toHaveDisplayValue("Keep current (Rex Delivery)"));
});

it.each([
  ["scope change", SCOPE, "plan", "Apply scope"],
  ["recompute", CONVERT, "convert", "Recompute conversion"],
])("holds the next %s at a refused version until the newer draft is read", async (_case, path, view, action) => {
  const { routes, writes } = openScoped(view, { ["POST " + path]: () => {
    routes.set("GET " + PLANS + "/shop", () => Response.json({}, { status: 503 }));
    return Response.json({ detail: { error: "newer_version", summary: "", version: 4 } }, { status: 409 });
  } });
  /** Change the goal, which makes the next Apply a new request. */
  const edit = (value: string) => path === SCOPE && fireEvent.change(screen.getByLabelText("Goal"), { target: { value } });
  await screen.findByRole("button", { name: action });
  edit("Refund twice");
  press(action);
  await screen.findByText("This draft has a newer version. Reload it to review your changes.");
  await screen.findByText("Refinement is unavailable. Try again later.");
  expect(screen.getByRole("button", { name: action })).toBeDisabled();
  edit("Refund once");
  expect(screen.getByRole("button", { name: action })).toBeDisabled();
  routes.set("GET " + PLANS + "/shop", () => Response.json(scoped(4)));
  press("Reload latest");
  await waitFor(() => expect(screen.getByRole("button", { name: action })).toBeEnabled());
  press(action);
  await waitFor(() => expect(writes.map(({ body }) => body.expected_version)).toEqual([3, 4]));
});

it("holds Apply scope after an unexpected component version until the draft is read", async () => {
  const { routes, writes } = openScoped("catalog");
  fireEvent.click(await screen.findByRole("button", { name: "Add to plan Slack" }));
  routes.set("POST " + UPDATE, () => {
    routes.set("GET " + PLANS + "/shop", () => Response.json({}, { status: 503 }));
    return Response.json(scoped(6, [sentApp(writes)]));
  });
  press("Apply scope");
  await screen.findByText("This draft changed while it was being saved. Reload it to review your changes.");
  await waitFor(() => expect(screen.getByRole("button", { name: "Reload latest" })).toBeEnabled());
  expect(screen.getByRole("button", { name: "Apply scope" })).toBeDisabled();
});

it.each([
  ["save", SAVE, "plan", "Save to Evals", "Reload plan"],
  ["recompute", CONVERT, "convert", "Recompute conversion", "Reload latest"],
])("keeps a refused %s when its reload cannot read the draft", async (_case, path, view, action, reload) => {
  const { routes, reads } = openScoped(view, {
    ["POST " + path]: () => Response.json({ detail: { error: "newer_version", summary: "", version: 4 } }, { status: 409 }),
  });
  fireEvent.click(await screen.findByRole("button", { name: action }));
  await waitFor(() => expect(screen.getByRole("button", { name: reload })).toBeEnabled());
  routes.set("GET " + PLANS + "/shop", () => Response.json({}, { status: 503 }));
  const before = reads.length;
  await act(async () => press(reload));
  await waitFor(() => expect(reads.length).toBeGreaterThan(before));
  await screen.findByText("Refinement is unavailable. Try again later.");
  expect(screen.getByRole("button", { name: reload })).toBeEnabled();
  routes.set("GET " + PLANS + "/shop", () => Response.json(scoped(4)));
  press(reload);
  await waitFor(() => expect(screen.queryByRole("button", { name: reload })).toBeNull());
  expect(screen.getByRole("button", { name: action })).toBeEnabled();
});

it("opens the newest plan on Scope & Situation when the link names none", async () => {
  const { reads } = open();
  expect(await screen.findByText("Retry billing")).toBeVisible();
  expect(screen.getByRole("button", { name: /^Scope & Situation/ })).toHaveAttribute("aria-pressed", "true");
  expect(location.search).toBe("?section=eval-planner&docs=tasks&plan=shop");
  expect(reads).not.toContain("/eval-planner/catalog/search");
});

/** A plan holding one note, one excluded component, sources, a gap, a live capture and checks. */
function counted(version = 3, fields: object = {}) {
  const base = detail(version);
  return { ...base, plan: { ...base.plan,
    sources: [{ name: "shop-api", role: "app" }, { name: "shop-web", role: null }],
    graph: { edges: [], nodes: [
      { id: "api", kind: "service", scope: "in_scope" }, { id: "db", kind: "database", scope: "in_scope" },
      { id: "ci", kind: "workflow_ci", scope: "out_of_scope" }, { id: "memo", kind: "human_note", scope: "in_scope" },
    ] },
    conversion: { gap_count: 1, items: [] },
    seed_plan: { recommended_schedule: "run_start_or_daily_capture", collectors: [] },
    checks: [{ id: "a", status: "verified" }, { id: "b", status: "pending" }, { id: "c", status: "failed" }],
    ...fields,
  } };
}

/** The badge text each tab shows, by tab name. */
function tabBadges() {
  return within(screen.getByRole("group", { name: "Eval planner views" })).getAllByRole("button").map((button) => button.textContent);
}

it("counts components, notes, gaps, live capture, checks and the catalog on the tabs", async () => {
  const { routes } = open("&plan=shop", {
    ["GET " + PLANS + "/shop"]: () => Response.json(counted()),
    "GET /eval-planner/catalog": () => Response.json({ format: 1, catalog: { counts: { total_indexed: 4890 } } }),
  });
  await opened("shop");
  await waitFor(() => expect(tabBadges()).toEqual([
    "Scope & Situation 2/3", "Canvas 21 note", "Convert & Gaps 1 gap", "Seeds & Grabbers Live capture", "Rehearse & Export 1/3", "App library 4,890",
  ]));
  const repos = within(screen.getByRole("list", { name: "Repositories in this plan" })).getAllByRole("listitem");
  expect(repos.map((item) => item.textContent)).toEqual(["shop-api", "shop-web"]);
  routes.set("GET " + PLANS + "/shop", () => Response.json(counted(4, {
    conversion: { gap_count: 0, items: [] }, seed_plan: { recommended_schedule: "once" }, builder_scaffold: { id: "s" },
  })));
  refresh();
  await waitFor(() => expect(tabBadges().slice(2, 5)).toEqual(["Convert & Gaps Ready", "Seeds & Grabbers ", "Rehearse & Export Scaffold saved"]));
});

it("claims neither gaps nor readiness for a plan that was never converted", async () => {
  open("&plan=shop", { ["GET " + PLANS + "/shop"]: () => Response.json(counted(3, { conversion: null, seed_plan: null, checks: null })) });
  await opened("shop");
  expect(tabBadges().slice(2, 5)).toEqual(["Convert & Gaps ", "Seeds & Grabbers ", "Rehearse & Export 0/0"]);
});

it("shows each plan's scope and gaps in the selector", async () => {
  open("&plan=shop", { ["GET " + PLANS]: () => Response.json({ format: 1, plans: [
    { ...SHOP, node_count: 59, in_scope_count: 19, gap_count: 1 }, { ...OTHER, node_count: 4, in_scope_count: 4, gap_count: null },
  ] }) });
  await opened("shop");
  const options = [...(screen.getByLabelText("Eval plan") as HTMLSelectElement).options].map((option) => option.text);
  expect(options).toEqual(["Choose a plan", "Checkout (19/59 in scope · 1 gap)", "Refunds (4/4 in scope)"]);
});

it("keeps the opened plan when a live update lists another one first", async () => {
  const { routes } = open();
  await opened("shop");
  routes.set("GET " + PLANS, () => Response.json({ format: 1, plans: [OTHER, SHOP] }));
  refresh();
  await waitFor(() => expect([...(screen.getByLabelText("Eval plan") as HTMLSelectElement).options].map(({ value }) => value)).toEqual(["", "bank", "shop"]));
  await opened("shop");
  expect(new URLSearchParams(location.search).get("plan")).toBe("shop");
});

it("leaves the new-plan form open when the plan list arrives after it", async () => {
  const list = Promise.withResolvers<Response>();
  open("", { ["GET " + PLANS]: () => list.promise });
  fireEvent.click(await screen.findByRole("button", { name: "New plan" }));
  await act(async () => list.resolve(Response.json({ format: 1, plans: [SHOP] })));
  expect(await screen.findByLabelText("Eval plan")).toHaveValue("");
  expect(new URLSearchParams(location.search).get("plan")).toBeNull();
  press("Cancel");
  await opened("shop");
});

it("keeps a plan just created open while Next has not reported its URL", async () => {
  const list = Promise.withResolvers<void>();
  open("", {
    ["GET " + PLANS]: async () => {
      await list.promise;
      return Response.json({ format: 1, plans: [SHOP] });
    },
    ["POST " + PLANS]: () => Response.json(detail(1, OTHER)),
  });
  fireEvent.click(await screen.findByRole("button", { name: "New plan" }));
  await act(async () => list.resolve());
  await screen.findByLabelText("Eval plan");
  vi.mocked(window.history.replaceState).mockImplementation((...args) => History.prototype.replaceState.apply(window.history, args));
  fireEvent.change(screen.getByLabelText("Plan name"), { target: { value: "Refunds" } });
  press("Create plan");
  await waitFor(() => expect(screen.queryByLabelText("Plan name")).toBeNull());
  act(tellSearch);
  await opened("bank");
  expect(new URLSearchParams(location.search).get("plan")).toBe("bank");
});

it("opens the deep scan brief from any tab, and again after another stage was read", async () => {
  const { writes } = open("&plan=shop&view=seeds");
  await opened("shop");
  press("Deep scan brief");
  await waitFor(() => expect(writes.map(({ body }) => body.stage)).toEqual(["deep_scan"]));
  press("seed capture");
  await waitFor(() => expect(writes.at(-1)?.body.stage).toBe("seed_capture"));
  press("Deep scan brief");
  expect(await screen.findByRole("button", { name: "deep scan" })).toHaveAttribute("aria-pressed", "true");
});

it("saves for the Eval Builder with the scaffold and points to Workflows, even through a lost reply", async () => {
  const { routes, writes } = open("&plan=shop", { ["POST " + SAVE]: () => new Response("?", { status: 503 }) });
  await opened("shop");
  press("Save for Eval Builder");
  await screen.findByRole("button", { name: "Retry save" });
  expect(screen.getByRole("button", { name: "Save to Evals" })).toBeDisabled();
  expect(screen.queryByRole("link", { name: "Open Workflows" })).toBeNull();
  routes.set("POST " + SAVE, () => Response.json(RECEIPT));
  press("Retry save");
  expect(await screen.findByRole("link", { name: "Open Workflows" })).toHaveAttribute("href", "/tasks?section=workflows");
  expect(writes[1]).toEqual(writes[0]);
  expect(writes[0].body).toMatchObject({ include_scaffold: true });
  expect(screen.getByRole("button", { name: "Update in Evals" })).toBeEnabled();
  press("Dismiss");
  expect(screen.queryByRole("link", { name: "Open Workflows" })).toBeNull();
});

const REPO = "0b6f3a52-6a0e-4a55-9d0e-1f5b0c1d2e3f";
const SCANNED = { source_id: REPO, name: "acme/shop", commit_sha: "c".repeat(40), folder: null, role: null };

/** Rescan the open plan from its sources, answering with this version. */
async function rescan(routes: ReturnType<typeof open>["routes"], answer: () => object) {
  routes.set("POST " + PLANS + "/shop/rescan", () => {
    const body = answer();
    routes.set("GET " + PLANS + "/shop", () => Response.json(body));
    return Response.json(body);
  });
  await opened("shop");
  press("Sources (1)");
  await waitFor(() => expect(screen.getByRole("button", { name: "Rescan repos" })).toBeEnabled());
  press("Rescan repos");
  press("Confirm scan");
}

it("closes Sources after a rescan and says what it read until dismissed or outdated", async () => {
  const sources = [SCANNED];
  const { routes } = open("&plan=shop", {
    ["GET " + PLANS + "/shop"]: () => Response.json(counted(3, { sources })),
    "GET /api/ge/repo-sources": () => Response.json([{
      source_id: REPO, full_name: "acme/shop", default_branch: "main", github_repo_id: 42, installation_id: 7,
      manifest_path: "se.toml", created_at: "2027-01-01T00:00:00Z", benchmarks: [], snapshot: null, snapshot_stale_at: null,
    }]),
  });
  await rescan(routes, () => ({ ...counted(4, { sources }), warnings: ["Skipped one link."] }));
  const said = "Scanned 1 repository into “Checkout” (2 in scope, 1 excluded).";
  const notice = () => screen.queryAllByRole("status").find((node) => node.textContent?.startsWith(said));
  await waitFor(() => expect(notice()).toBeVisible());
  expect(within(notice()!).getByText("Skipped one link.")).toBeVisible();
  expect(screen.queryByRole("region", { name: "Repositories" })).toBeNull();
  routes.set("GET " + PLANS + "/shop", () => Response.json(counted(5, { sources })));
  refresh();
  expect(await screen.findByText("Version 5")).toBeVisible();
  expect(notice()).toBeUndefined();
  await rescan(routes, () => counted(6, { sources }));
  await waitFor(() => expect(notice()).toBeVisible());
  press("Dismiss");
  expect(notice()).toBeUndefined();
});

it("wires planVersion and writes into Convert & Gaps so candidate and fidelity controls work on the Convert route", async () => {
  const planWithItem = counted(3, {
    conversion: {
      gap_count: 1,
      items: [
        {
          node_id: "api",
          label: "Shop API",
          kind: "external_saas",
          fidelity: "extended",
          resolution: "build_new_fake",
          match_name: "old-fake",
          needs_agent_action: true,
          candidates: [{ id: "new-fake", name: "new-fake", tier: "sim_tool", quality_rating: "strong" }],
        },
      ],
    },
  });
  const { writes } = open("&plan=shop&view=convert", {
    ["GET " + PLANS + "/shop"]: () => Response.json(planWithItem),
    ["POST " + PLANS + "/shop/scope"]: () => Response.json(counted(4)),
  });
  await opened("shop");
  const gapsTable = await screen.findByRole("table", { name: "Fakes, Stubs & Harvesters to Build / Extend" });
  expect(within(gapsTable).getByRole("button", { name: "Use this" })).toBeVisible();
  const offButton = within(gapsTable).getByRole("button", { name: "Off" });
  expect(offButton).toBeEnabled();
  fireEvent.click(offButton);
  await waitFor(() => expect(writes).toEqual([{ path: PLANS + "/shop/scope", body: {
    request_id: UUID, expected_version: 3, fidelity_overrides: { api: "off" }, auto_convert: true,
  } }]));
});
