import { chooseModel } from "@/components/loop-model-combobox.test-support";
import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { parseRefinementSettings, refinementKeys } from "@/data/refinement-client";
import type { TraceFolderDetail } from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { LoopSettingsCard } from "./loop-settings";

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000001694";
const PATH = `/refinement/workflows/${WF}/settings`;
const NOTICE = `refinement_models:${USER}`;
const folder: TraceFolderDetail = {
  folder_id: WF, owner_id: USER, name: "Rex lanes", created_at: "2026-12-25T10:00:00Z",
  groups: [], refinement: { repository: null },
};

/** Current settings response with one saved model and three ways it can appear in the catalog. */
function settings(state: "listed" | "cross-cli" | "gone" | "saved", lane?: string, owner = true) {
  const alternate = { value: "other-model", efforts: ["medium"] };
  const replacement = { value: "replacement-model", efforts: ["high"] };
  const selected = { value: "shared-model", efforts: ["medium"], added: true };
  const choices = [
    { value: "claude", label: "Claude Code", models: [replacement, alternate, ...(state === "listed" ? [selected] : [])] },
    { value: "codex", label: "Codex", models: state === "gone" ? [] : [selected] },
  ];
  /** Workflow fields and (when requested) the lane's own model and effort. */
  const records = (scope: string | null) => {
    const base = {
      workflow: WF, lane: scope, help: "", placeholder: null, choices: null, set: true,
      inherited_from: scope ? "lane" : "workflow", withheld: null,
    };
    return [
      { ...base, name: "cli", type: "choice", label: "Agent CLI", value: "claude",
        choices: owner ? choices : choices.map(({ value, label }) => ({ value, label })) },
      { ...base, name: "model", type: "model", label: "Model", value: state === "saved" ? alternate.value : selected.value,
        ...(state === "cross-cli" ? { instead: replacement.value } : {}) },
      { ...base, name: "effort", type: "effort", label: "Effort", value: "medium" },
    ];
  };
  return { format: 1, settings: [...records(null), ...(lane ? records(lane) : [])], setting_texts: [] };
}

/** Mock the HTTP boundary and capture every scoped save. */
function stubSettings(data: ReturnType<typeof settings>) {
  const state = {
    data,
    reads: [] as string[],
    writes: [] as { field: string; value: unknown; lane?: string }[],
    read: null as Promise<Response> | null,
    write: null as Promise<Response> | null,
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    const path = url.pathname.replace(/^.*?(\/refinement\/)/, "$1");
    if (path === PATH) {
      state.reads.push(url.searchParams.get("lane") ?? "");
      return state.read ?? Response.json(state.data);
    }
    if (path.startsWith(`${PATH}/`) && init?.method === "POST") {
      state.writes.push({ field: path.slice(PATH.length + 1), ...JSON.parse(String(init.body)) });
      return state.write ?? Response.json(state.data);
    }
    if (url.pathname.endsWith("/database")) return Response.json({ is_set: false, connections: [] });
    if (url.pathname.endsWith("/credentials")) return Response.json({ clis: [], choices: [], picks: [] });
    if (url.pathname.endsWith("/staged-settings")) return Response.json({ settings: [] });
    throw new Error(`Unexpected fixture request: ${url.pathname}`);
  }));
  return state;
}

/** Mount a card with the same fresh-cache behavior as the app. */
function mount(lane?: string, detail = folder, client = new QueryClient({
  defaultOptions: { queries: { retry: false, staleTime: 30_000 } },
})) {
  const { Wrapper } = liveWrapper(client);
  return { ...render(<LoopSettingsCard folder={detail} userId={USER} lane={lane} />, { wrapper: Wrapper }), client };
}

/** Deliver an owner-model notice through the live-event subscription. */
async function catalogNotice() {
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  await act(async () => emitChange([NOTICE]));
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it.each([undefined, "build"])("keeps the selected model and effort after catalog removal in scope %s", async (lane) => {
  const service = stubSettings(settings("listed", lane));
  mount(lane);
  const model = await screen.findByRole("button", { name: /^Model:/ });
  const effort = screen.getByRole("combobox", { name: "Effort" });
  /** Read the saved effort, default and available levels in menu order. */
  const levels = () => within(effort).getAllByRole("option").map((option) => option.getAttribute("value"));
  expect(model).toHaveTextContent("shared-model");
  expect(effort).toHaveValue("medium");
  expect(service.writes).toEqual([]);

  service.data = settings("cross-cli", lane);
  await catalogNotice();
  await waitFor(() => expect(levels()).toEqual(["medium", "", "high"]));
  expect(service.writes).toEqual([]);
  expect(model).toHaveTextContent("shared-model");
  expect(effort).toHaveValue("medium");

  service.data = settings("gone", lane);
  await catalogNotice();
  await waitFor(() => expect(levels()).toEqual(["", "none", "minimal", "high", "medium"]));
  expect(model).toHaveTextContent("shared-model");
  expect(effort).toHaveValue("medium");
  expect(service.writes).toEqual([]);

  service.data = settings("cross-cli", lane);
  await catalogNotice();
  await waitFor(() => expect(levels()).toEqual(["medium", "", "high"]));
  expect(service.writes).toEqual([]);
});

it("reads settings again when returning to a scope with a fresh cached selection", async () => {
  const service = stubSettings(settings("listed", "build"));
  const view = mount("build");
  expect(await screen.findByRole("button", { name: /^Model:/ })).toHaveTextContent("shared-model");
  view.rerender(<LoopSettingsCard folder={folder} userId={USER} />);
  await waitFor(() => expect(service.reads).toContain(""));
  service.data = settings("cross-cli", "build");
  view.rerender(<LoopSettingsCard folder={folder} userId={USER} lane="build" />);
  await waitFor(() => expect(service.writes).toEqual([
    { field: "model", lane: "build", value: "replacement-model" },
    { field: "effort", lane: "build", value: "" },
  ]));
});

it("waits for a successful opening read before repairing a cached mismatch", async () => {
  const service = stubSettings(settings("listed"));
  const cached = settings("cross-cli");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  client.setQueryData([...refinementKeys.settings(USER, WF), ""], parseRefinementSettings(cached));
  const opening = Promise.withResolvers<Response>();
  service.read = opening.promise;
  mount(undefined, folder, client);
  await screen.findByRole("button", { name: /^Model:/ });
  expect(service.writes).toEqual([]);

  await act(async () => opening.resolve(Response.json({}, { status: 503 })));
  expect(await screen.findByRole("button", { name: "Retry" })).toBeVisible();
  expect(service.writes).toEqual([]);

  service.read = null;
  service.data = cached;
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(service.writes).toEqual([
    { field: "model", value: "replacement-model" },
    { field: "effort", value: "" },
  ]));
});

it.each([false, true])("keeps an explicit pick made during the opening read (refused: %s)", async (refused) => {
  const service = stubSettings(settings("cross-cli"));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  client.setQueryData([...refinementKeys.settings(USER, WF), ""], parseRefinementSettings(settings("listed")));
  await client.invalidateQueries({ queryKey: refinementKeys.settings(USER, WF), refetchType: "none" });
  const opening = Promise.withResolvers<Response>();
  const picked = Promise.withResolvers<Response>();
  service.read = opening.promise;
  service.write = picked.promise;
  mount(undefined, folder, client);

  const model = await screen.findByRole("button", { name: /^Model:/ });
  chooseModel(model, "other-model");
  const writes = [{ field: "model", value: "other-model" }];
  await waitFor(() => expect(service.writes).toEqual(writes));
  await act(async () => opening.resolve(Response.json(service.data)));
  expect(model).toHaveTextContent("other-model");
  expect(service.writes).toEqual(writes);

  service.read = null;
  if (!refused) service.data = settings("saved");
  await act(async () => picked.resolve(refused
    ? Response.json({ detail: "Model refused." }, { status: 422 })
    : Response.json(service.data)));
  if (refused) expect(await screen.findByRole("alert")).toHaveTextContent("Not saved: Model refused.");
  else expect(await screen.findByText("Saved.")).toBeVisible();

  await catalogNotice();
  await waitFor(() => expect(model).toHaveTextContent(refused ? "shared-model" : "other-model"));
  expect(service.writes).toEqual(writes);
});

it("keeps a disabled card and a shared reader out of the opening repair", async () => {
  const service = stubSettings(settings("cross-cli", undefined, false));
  const disabled = mount(undefined, { ...folder, refinement: undefined });
  expect(screen.getByText(/Refinement is not switched on yet\./)).toBeVisible();
  expect(service.reads).toEqual([]);
  expect(service.writes).toEqual([]);
  disabled.unmount();

  mount(undefined, { ...folder, owner_id: "other-owner" });
  fireEvent.click(screen.getByRole("region", { name: "Loop settings" }).querySelector("summary")!);
  const group = await screen.findByRole("group", { name: "Model" });
  expect(within(group).getByText("replacement-model")).toBeVisible();
  expect(screen.queryByRole("button", { name: /^Model:/ })).toBeNull();
  expect(streamSubjects()).not.toContain(NOTICE);
  expect(service.writes).toEqual([]);
});

it("does not start a repair after an effort pick fails before the opening read", async () => {
  const service = stubSettings(settings("cross-cli"));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  client.setQueryData([...refinementKeys.settings(USER, WF), ""], parseRefinementSettings(settings("listed")));
  const opening = Promise.withResolvers<Response>();
  service.read = opening.promise;
  service.write = Promise.resolve(Response.json({ detail: "Effort refused." }, { status: 422 }));
  mount(undefined, folder, client);

  const effort = await screen.findByRole("combobox", { name: "Effort" });
  fireEvent.change(effort, { target: { value: "" } });
  expect(await screen.findByRole("alert")).toHaveTextContent("Not saved: Effort refused.");
  await act(async () => opening.resolve(Response.json(service.data)));
  await within(effort).findByRole("option", { name: "high" });

  expect(service.writes).toEqual([{ field: "effort", value: "" }]);
  expect(effort).toHaveValue("medium");
});

it("does not start a repair when split fields appear after an empty opening read", async () => {
  const service = stubSettings({ ...settings("listed"), settings: [] });
  mount();
  fireEvent.click(screen.getByRole("region", { name: "Loop settings" }).querySelector("summary")!);
  expect(await screen.findByText("No settings returned for this scope.")).toBeVisible();

  service.data = settings("cross-cli");
  await catalogNotice();
  expect(await screen.findByRole("button", { name: /^Model:/ })).toHaveTextContent("shared-model");
  expect(service.writes).toEqual([]);
});
