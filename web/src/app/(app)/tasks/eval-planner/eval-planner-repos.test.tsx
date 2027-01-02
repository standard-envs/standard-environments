import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { PRESETS, setIdentity } from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { EvalPlannerWorkspace } from "./eval-planner-workspace";

const owner = PRESETS.lab.userId;
const id = "ea83c2a2-b3e0-4152-9bfc-dfeecf6cb17d";
const repo = {
  source_id: id, full_name: "team/store", default_branch: "main", github_repo_id: 42, installation_id: 7,
  manifest_path: "se.toml", created_at: "2027-01-01T00:00:00Z", benchmarks: [], snapshot: null, snapshot_stale_at: null,
};
const saved = { name: "old/store", source_id: id, folder: null, role: "web", commit_sha: "a".repeat(40) };
const plan = { id: "shop", name: "Shop" };
const base = "/api/ge/refinement/eval-planner/plans";
const create = "Create draft from repos";
const rescan = "Rescan repos";
const lookup = vi.hoisted(() => vi.fn());
vi.mock("@/components/repo-imports", () => ({ useRepoSources: lookup }));
vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams(location.search) }));

/** An owner projection with warnings outside the plan and no saved branch. */
function detail(version = 3, sources: unknown[] = [saved]) {
  return { format: 1, version, warnings: ["No database detected"], plan: {
    ...plan, sources, graph: { nodes: [], edges: [] }, scope_profile: {}, conversion: null, seed_plan: null, checks: [], notes: [],
  } };
}

/** Drive the real workspace, query cache and HTTP client with controlled responses. */
async function open(initial: ReturnType<typeof detail> | null = detail(), view = "plan") {
  const writes: { path: string; body: Record<string, unknown> }[] = [];
  const api = {
    read: initial ?? detail(1),
    reload: undefined as Promise<Response> | undefined,
    send: async () => Response.json(detail(4)),
  };
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const path = new URL(url, location.origin).pathname;
    if (init?.method === "POST") {
      writes.push({ path, body: JSON.parse(String(init.body)) });
      return api.send();
    }
    if (path === base) return Response.json({ format: 1, plans: [plan, { id: "other", name: "Other" }] });
    if (path === base + "/shop") return api.reload ?? Response.json(api.read);
    if (path === base + "/other") return Response.json({ ...detail(), plan: { ...detail().plan, id: "other", name: "Other" } });
    if (path.endsWith("/trace-folders")) return Response.json([]);
    if (path.endsWith("/status")) return Response.json({ configured: true });
    if (path.endsWith("/catalog")) return Response.json({ format: 1, catalog: {} });
    throw new Error(path);
  });
  history.replaceState({}, "", `/tasks?section=eval-planner&view=${view}` + (initial ? "&plan=shop" : ""));
  const { Wrapper, client } = liveWrapper();
  const { rerender } = render(<EvalPlannerWorkspace userId={owner} />, { wrapper: Wrapper });
  const refresh = (userId = owner) => rerender(<EvalPlannerWorkspace userId={userId} />);
  fireEvent.click(await screen.findByRole("button", { name: initial ? /^Sources/ : "New plan" }));
  await screen.findByRole("region", { name: "Repositories" });
  return { api, writes, refresh, client };
}

/** Find one button by its accessible name. */
function button(name: string) {
  return screen.getByRole("button", { name });
}

/** Wait until this plan is selected and its own actions are on screen. */
async function opened(name: string) {
  await waitFor(() => {
    expect(screen.getByLabelText("Eval plan")).toHaveValue(name);
    expect(button("Delete plan")).toBeVisible();
  });
}

/** Change the named input as the owner would. */
function fill(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

/** Add a connection, with optional folder and branch. */
function add(folder = "", branch = "") {
  fill("GitHub repository", id);
  fill("Subfolder", folder);
  fill("Branch", branch);
  fireEvent.click(button("Add repository"));
}

/** Open the review and submit it. */
function submit(action = rescan) {
  fireEvent.click(button(action));
  fireEvent.click(button("Confirm scan"));
}

beforeEach(() => {
  installFakeEventSource();
  setIdentity(PRESETS.lab);
  lookup.mockReturnValue({ lookupState: "ready", data: [repo], refetch: vi.fn() });
});
afterEach(() => vi.unstubAllGlobals());

it("reviews the ordered selectors, omits blanks and locks blank creation until the scan answers", async () => {
  const { api, writes, refresh } = await open(null);
  const reply = Promise.withResolvers<Response>();
  api.send = () => reply.promise;
  fill("Plan name", " Shop ");
  fill("Role", " service ");
  add(" services/pay ments ", " topic/ui ");
  add();
  fireEvent.click(button(create));
  const modal = screen.getByRole("dialog", { name: create });
  expect(modal).toHaveTextContent("Shop");
  expect(modal).toHaveTextContent("topic/ui · services/pay ments · service");
  expect(modal).toHaveTextContent("Default branch · Repository root");
  const confirm = button("Confirm scan");
  act(() => { confirm.click(); confirm.click(); });
  expect(button("Create plan")).toBeDisabled();
  expect(screen.getByText("Scanning repositories…")).toBeVisible();
  expect(writes).toEqual([{ path: base, body: {
    name: "Shop", auto_convert: true, request_id: expect.stringMatching(/^[a-f0-9-]{36}$/),
    sources: [{ repo_source_id: id, folder: "services/pay ments", ref: "topic/ui", role: "service" }, { repo_source_id: id }],
  } }]);
  fill("Eval plan", "other");
  refresh();
  await act(async () => reply.resolve(Response.json(detail(1))));
  expect(location.search).toContain("plan=other");
  await opened("other");
}, 2000);

it("preserves unpaired and invalid rows until removal and reviews replacements with the actual version", async () => {
  const gone = { ...saved, source_id: "a9052e90-658a-4e4b-8a67-efb5e54a23d9", name: "gone/api" };
  const { writes, api } = await open(detail(6, [saved, gone, { name: "legacy" }]));
  api.send = async () => Response.json(detail(7, [{ ...saved, commit_sha: "b".repeat(40) }]));
  expect(screen.getByText(/Previous branch unavailable/)).toBeVisible();
  expect(screen.getByText(/Saved · old\/store/)).toHaveTextContent(saved.commit_sha);
  expect(screen.getByText(/Saved · gone/)).toHaveTextContent(gone.source_id);
  expect(button(rescan)).toBeDisabled();
  fireEvent.click(screen.getAllByRole("button", { name: "Remove" })[1]);
  expect(button(rescan)).toBeDisabled();
  fireEvent.click(screen.getAllByRole("button", { name: "Remove" })[1]);
  fireEvent.click(button("Edit"));
  expect(screen.getByLabelText("Branch")).toHaveValue("");
  fill("Branch", "release");
  fireEvent.click(button("Save selection"));
  fireEvent.click(button(rescan));
  const modal = screen.getByRole("dialog");
  expect(modal).toHaveTextContent("replaces the existing sources and refreshes scope and conversion");
  expect(modal).toHaveTextContent("Remove gone/api");
  expect(modal).toHaveTextContent("Remove legacy");
  expect(modal).toHaveTextContent("Version 6");
  fireEvent.click(button("Confirm scan"));
  expect(await screen.findByText(/^Scanned 1 repository into “Shop”/)).toBeVisible();
  expect(screen.getByText("No database detected")).toBeVisible();
  fireEvent.click(button("Sources (1)"));
  expect(screen.getByText(/Saved · old\/store/)).toHaveTextContent("b".repeat(40));
  expect(writes).toEqual([{ path: base + "/shop/rescan", body: {
    request_id: expect.any(String), expected_version: 6, auto_convert: true,
    sources: [{ repo_source_id: id, ref: "release", role: "web" }],
  } }]);
});

it("rejects nonrelative folders and duplicate selections across branches", async () => {
  await open();
  fill("GitHub repository", id);
  for (const path of ["/a", "C:/a", "a/../b", "./a", "a//b", "a/", "a\\b"]) {
    fill("Subfolder", path);
    expect(button("Add repository")).toBeDisabled();
    expect(screen.getByText(/Use a relative subfolder/)).toBeVisible();
  }
  add("  ", "main");
  expect(button(rescan)).toBeDisabled();
  expect(screen.getByText(/each folder once/)).toBeVisible();
});

it("keeps Cancel first, wraps focus and invalidates a review when the connection changes", async () => {
  const { refresh, writes } = await open();
  const opener = button(rescan);
  opener.focus();
  fireEvent.click(opener);
  const cancel = button("Cancel");
  expect(cancel).toHaveFocus();
  fireEvent.keyDown(cancel, { key: "Tab", shiftKey: true });
  expect(button("Confirm scan")).toHaveFocus();
  fireEvent.keyDown(button("Confirm scan"), { key: "Tab" });
  expect(cancel).toHaveFocus();
  const retry = vi.fn();
  for (const lookupState of ["waiting", "failed"]) {
    lookup.mockReturnValue({ lookupState, data: [repo], refetch: retry });
    refresh();
    expect(button("Confirm scan")).toBeDisabled();
  }
  fireEvent.click(button("Retry"));
  expect(retry).toHaveBeenCalledOnce();
  lookup.mockReturnValue({ lookupState: "ready", data: [] });
  refresh();
  expect(button("Confirm scan")).toBeDisabled();
  lookup.mockReturnValue({ lookupState: "ready", data: [{ ...repo, full_name: "new/store" }] });
  refresh();
  expect(button("Confirm scan")).toBeDisabled();
  fireEvent.keyDown(cancel, { key: "Escape" });
  expect(opener).toHaveFocus();
  fireEvent.click(opener);
  expect(within(screen.getByRole("dialog")).getByText("new/store")).toBeVisible();
  fireEvent.click(button("Cancel"));
  expect(writes).toEqual([]);
});

it("holds every draft action and keeps a newer live draft when the receipt is older", async () => {
  const { api } = await open();
  const reply = Promise.withResolvers<Response>();
  api.send = () => reply.promise;
  submit();
  for (const name of [rescan, "Save to Evals", "Delete plan", "Apply scope"]) expect(button(name)).toBeDisabled();
  api.read = detail(5, [{ ...saved, role: "new role" }]);
  act(() => emitChange([`refinement_evals:${owner}`]));
  await screen.findByText("Version 5");
  await act(async () => reply.resolve(Response.json(detail(4))));
  expect(screen.getByText("Version 5")).toBeVisible();
  expect(screen.queryByText(/^Scanned/)).toBeNull();
  fireEvent.click(button("Sources (1)"));
  expect(screen.getByText(/Saved · old\/store/)).toHaveTextContent("new role");
}, 2000);

it("keeps stale edits and requires review of newly attached rows on reload", async () => {
  const { api, writes } = await open();
  add("frontend", "next");
  fireEvent.click(button(rescan));
  api.read = detail(8, [saved, { ...saved, name: "api", folder: "api" }]);
  act(() => emitChange([`refinement_evals:${owner}`]));
  await screen.findByText("Version 8");
  expect(button("Confirm scan")).toBeDisabled();
  fireEvent.click(button("Cancel"));
  expect(button(rescan)).toBeDisabled();
  expect(button("Reload latest")).toHaveClass("bg-default", "text-text");
  fireEvent.click(button("Reload latest"));
  await waitFor(() => expect(button(rescan)).toBeEnabled());
  submit();
  expect(writes[0].body).toMatchObject({ expected_version: 8, sources: [
    { repo_source_id: id }, { repo_source_id: id, ref: "next", folder: "frontend" }, { repo_source_id: id, folder: "api" },
  ] });
});

it("replays a lost response exactly and requires reconciliation after a moved branch", async () => {
  const { api, writes } = await open();
  api.send = async () => new Response("?", { status: 200 });
  submit();
  await screen.findByRole("button", { name: "Retry scan" });
  expect(writes).toHaveLength(1);
  api.send = async () => Response.json({ detail: { error: "different_form", summary: "Refused" } }, { status: 409 });
  submit("Retry scan");
  expect(await screen.findByText(/branch may have moved/)).toBeVisible();
  expect(writes[1]).toEqual(writes[0]);
  expect(button(rescan)).toBeDisabled();
  fireEvent.click(button("Reload latest"));
  await waitFor(() => expect(button(rescan)).toBeEnabled());
  submit();
  expect(writes[2].body.request_id).not.toEqual(writes[0].body.request_id);
});

it("keeps the same name's blank create separate from an uncertain scan", async () => {
  const { api, writes } = await open(null);
  api.send = async () => Response.json({}, { status: 503 });
  fill("Plan name", "Shop");
  add();
  submit(create);
  await screen.findByRole("button", { name: "Retry scan" });
  fireEvent.click(button("Create plan"));
  await waitFor(() => expect(writes).toHaveLength(2));
  expect(writes[1].body).toEqual({ name: "Shop", request_id: expect.any(String) });
  expect(writes[1].body.request_id).not.toEqual(writes[0].body.request_id);
  submit("Retry scan");
  expect(writes[2]).toEqual(writes[0]);
});

it("allows 100 distinct folders but blocks the next selection", async () => {
  const folders = Array.from({ length: 100 }, (_, i) => ({ ...saved, name: `shop-${i}`, folder: `dir-${i}` }));
  await open(detail(2, folders));
  expect(button(rescan)).toBeEnabled();
  add("more");
  expect(screen.getByText(/at most 100/)).toBeVisible();
  expect(button(rescan)).toBeDisabled();
});

it("counts a default selection separately from explicit branches and shares lookups across folders", async () => {
  await open(detail(), "canvas");
  for (let i = 1; i <= 19; i++) add(`dir-${i}`, `branch-${i}`);
  add("again", "branch-1");
  expect(button(rescan)).toBeEnabled();
  add("other", "main");
  expect(screen.getByText(/at most 20/)).toBeVisible();
  expect(button(rescan)).toBeDisabled();
});

it.each([
  [402, "payment"], [409, "Repository unavailable"], [422, "5,000 files"], [429, "busy"], [502, "could not answer"], [503, "unavailable"],
] as const)("explains HTTP %i separately from version conflicts", async (status, message) => {
  const { api } = await open();
  api.send = async () => Response.json({ detail: "Repository unavailable" }, { status });
  submit();
  expect(await screen.findByRole("alert")).toHaveTextContent(message);
  expect(screen.queryByRole("button", { name: "Reload latest" })).toBeNull();
});

it("checks the source separately on 404 and hides the draft on access refusal", async () => {
  const refetch = vi.fn();
  lookup.mockReturnValue({ lookupState: "ready", data: [repo], refetch });
  const { api } = await open();
  api.send = async () => Response.json({}, { status: 404 });
  api.read = detail(4);
  submit();
  expect(await screen.findByText("Version 4")).toBeVisible();
  expect(refetch).toHaveBeenCalledOnce();
  fireEvent.click(button("Reload latest"));
  await waitFor(() => expect(button(rescan)).toBeEnabled());
  api.send = async () => Response.json({}, { status: 403 });
  submit();
  expect(await screen.findByText(/Sign in to access/)).toBeVisible();
  expect(screen.queryByText("Version 4")).toBeNull();
  expect(screen.queryByText(/old\/store/)).toBeNull();
});

it("pins an uncertain rescan to the original version even when refresh sees a newer draft", async () => {
  const { api, writes } = await open();
  api.read = detail(4);
  api.send = async () => Response.json({ ...detail(4), plan: { ...plan, id: "other" } });
  submit();
  await screen.findByText("Version 4");
  expect(button("Retry scan")).toBeEnabled();
  api.send = async () => Response.json(detail(4));
  fireEvent.click(button("Retry scan"));
  expect(screen.getByRole("dialog")).toHaveTextContent("The current draft is version 4. Retry still uses version 3.");
  fireEvent.click(button("Confirm scan"));
  expect(writes[1]).toEqual(writes[0]);
  expect(await screen.findByText(/^Scanned 1 repository into “Shop”/)).toBeVisible();
});

it("keeps staged edits on a newer_version conflict until Reload latest", async () => {
  const { api, writes } = await open();
  api.send = async () => Response.json({ detail: { error: "newer_version", summary: "Refused", version: 4 } }, { status: 409 });
  add("app");
  submit();
  expect(await screen.findByText(/has a newer version/)).toBeVisible();
  expect(button(rescan)).toBeDisabled();
  fireEvent.click(button("Reload latest"));
  await waitFor(() => expect(screen.getAllByRole("button", { name: "Edit" })[0]).toBeEnabled());
  expect(button(rescan)).toBeDisabled();
  api.read = detail(4);
  fireEvent.click(button("Reload latest"));
  await waitFor(() => expect(button(rescan)).toBeEnabled());
  submit();
  expect(writes[1].body.expected_version).toBe(4);
  expect(writes[1].body.sources).toEqual(writes[0].body.sources);
  expect(writes[1].body.request_id).not.toBe(writes[0].body.request_id);
});

it("drops the old owner's create inputs and ignores its late receipt", async () => {
  const { api, client, refresh } = await open(null);
  const reply = Promise.withResolvers<Response>();
  api.send = () => reply.promise;
  fill("Plan name", "Shop");
  add();
  submit(create);
  refresh("other-user");
  await act(async () => reply.resolve(Response.json({ ...detail(1), plan: { ...detail(1).plan, id: "made" } })));
  expect(location.search).not.toContain("plan=made");
  fireEvent.click(await screen.findByRole("button", { name: "New plan" }));
  expect(screen.getByLabelText("Plan name")).toHaveValue("");
  expect(screen.queryByText("Default branch")).toBeNull();
  expect(client.getQueryData(["eval-planner", owner, "draft", "made"])).toBeUndefined();
}, 2000);

it("reloads untouched saved metadata while retaining an edited branch and a removal", async () => {
  const sibling = { ...saved, name: "store-2", folder: "api" };
  const removed = { ...saved, name: "store-3", folder: "gone" };
  const { api, writes } = await open(detail(3, [saved, sibling, removed]));
  fireEvent.click(screen.getAllByRole("button", { name: "Remove" })[2]);
  fireEvent.click(screen.getAllByRole("button", { name: "Edit" })[0]);
  fill("Branch", "qa");
  fireEvent.click(button("Save selection"));
  api.read = detail(5, [{ ...saved, commit_sha: "c".repeat(40) }, { ...sibling, role: "service" }, removed]);
  act(() => emitChange([`refinement_evals:${owner}`]));
  await screen.findByText("Version 5");
  fireEvent.click(button("Reload latest"));
  await waitFor(() => expect(button(rescan)).toBeEnabled());
  expect(screen.getByText(/Saved · store-2/)).toHaveTextContent("service");
  expect(screen.getByText(/Saved · old\/store/)).toHaveTextContent("c".repeat(40));
  fireEvent.click(button(rescan));
  expect(screen.getByRole("dialog")).toHaveTextContent("Remove store-3");
  fireEvent.click(button("Confirm scan"));
  expect(writes[0].body.sources).toEqual([
    { repo_source_id: id, ref: "qa", role: "web" }, { repo_source_id: id, folder: "api", role: "service" },
  ]);
});

it("treats an incomplete scan receipt as uncertain without erasing the saved draft", async () => {
  const { api } = await open();
  api.send = async () => Response.json(detail(4, []));
  submit();
  await waitFor(() => expect(screen.queryByText("Scanning repositories…")).toBeNull());
  expect(screen.queryByRole("button", { name: "Retry scan" })).toBeVisible();
  expect(screen.getByText("Version 3")).toBeVisible();
  expect(screen.getByText(/Saved · old\/store/)).toHaveTextContent(saved.commit_sha);
});

it("keeps stale edits on the original draft when a reload switches to a cached draft", async () => {
  const { api, refresh } = await open(detail(2));
  fill("Eval plan", "other");
  refresh();
  await opened("other");
  fill("Eval plan", "shop");
  refresh();
  add("frontend");
  api.read = detail(3, [{ ...saved, role: "service" }]);
  act(() => emitChange([`refinement_evals:${owner}`]));
  await screen.findByText("Version 3");
  const reply = Promise.withResolvers<Response>();
  api.reload = reply.promise;
  fireEvent.click(button("Reload latest"));
  fill("Eval plan", "other");
  refresh();
  await act(async () => reply.resolve(Response.json(api.read)));
  api.reload = undefined;
  await opened("other");
  fill("Eval plan", "shop");
  refresh();
  expect(screen.getByText(/frontend/)).toBeVisible();
  expect(button(rescan)).toBeDisabled();
  fireEvent.click(button("Reload latest"));
  await waitFor(() => expect(button(rescan)).toBeEnabled());
  expect(screen.getByText(/Saved · old\/store/)).toHaveTextContent("service");
}, 2000);
