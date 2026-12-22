import { DATASET_GROUPS, FIRST, groupsResponse, mount, synced } from "./benchmark-analyze.test-support";
import { QueryClient } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { fetchAnalyzeBoardStatus } from "@/data/analyze-board";
import { fetchCustomBenchmarkJson } from "@/data/custom-benchmarks-client";
import { getSnapshot } from "@/lib/identity-store";
import { pageReplica, pageRow } from "@/lib/zero-leaderboard-page.test-support";
import groupPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";

const KINDS = ["custom", "dataset"] as const;
const [EMPTY, OWN] = DATASET_GROUPS.groups;
const THIRD = { ...OWN, group_id: "33333333-0000-4000-8000-000000000003", name: "Group 3" };
const GROUPS = [EMPTY, OWN, THIRD];

/** Which group each page or board read asked for, in order. */
const openedGroups = () => vi.mocked(fetchCustomBenchmarkJson).mock.calls.flatMap(([path]) => {
  const custom = /\/leaderboard\?/.test(path) && new URLSearchParams(path.split("?")[1]).get("group_id");
  const dataset = /\/leaderboard\/groups\/([^/]+)\/leaderboard/.exec(path)?.[1];
  return custom || dataset ? [custom || dataset] : [];
});
const boardGroups = () => vi.mocked(fetchAnalyzeBoardStatus).mock.calls.map(([source]) => "groupId" in source ? source.groupId : null);
const listReads = () => vi.mocked(fetchCustomBenchmarkJson).mock.calls.filter(([path]) => /\/leaderboard\/groups(\/summary)?$/.test(path));
const reads = () => [...vi.mocked(fetchCustomBenchmarkJson).mock.calls.map(([path]) => path), ...boardGroups()].sort();

/** Serve a list whose answer names *opens*; a missing name is an API from before the field. */
function serve(opens?: string | null, groups = GROUPS) {
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    const list = { ...DATASET_GROUPS, groups, ...(opens === undefined ? {} : { opens_group_id: opens }) };
    return /\/leaderboard\/groups(\/summary)?$/.test(path) ? list : groupsResponse(path);
  });
}

/** Start from a link that names no group and no rows. */
function visit(search = "") { window.history.replaceState(null, "", `/?view=analyze${search}`); }

/** The saved choice of a group, which the page restores on the next visit. */
const remembered = () => localStorage.getItem(`ge.leaderboard-group:${getSnapshot().userId}:${FIRST}`);
const selector = () => screen.findByRole("combobox", { name: "Leaderboard group" });

it.each(KINDS)("opens a %s benchmark on the group its list names, saving no choice", async (kind) => {
  serve(OWN.group_id);
  visit();
  const entries = window.history.length;
  mount(kind);
  await waitFor(async () => expect(await selector()).toHaveValue(OWN.group_id));
  await waitFor(() => expect(boardGroups()).toEqual([OWN.group_id]));
  expect(new Set(openedGroups())).toEqual(new Set([OWN.group_id]));
  expect(new URLSearchParams(window.location.search).has("leaderboard_group")).toBe(false);
  expect(remembered()).toBeNull();
  expect(window.history.length).toBe(entries);
  expect(listReads()).toHaveLength(1);
});

it.each(KINDS)("keeps the %s group a link names over the one with results", async (kind) => {
  serve(OWN.group_id);
  visit(`&leaderboard_group=${EMPTY.group_id}`);
  mount(kind);
  await waitFor(() => expect(boardGroups()).toEqual([EMPTY.group_id]));
  expect(await selector()).toHaveValue(EMPTY.group_id);
  expect(openedGroups()).not.toContain(OWN.group_id);
});

it.each(KINDS)("keeps the %s group this viewer chose before over the one with results", async (kind) => {
  serve(OWN.group_id);
  visit();
  localStorage.setItem(`ge.leaderboard-group:${getSnapshot().userId}:${FIRST}`, JSON.stringify([THIRD.group_id, null]));
  mount(kind);
  await waitFor(() => expect(boardGroups()).toEqual([THIRD.group_id]));
  expect(await selector()).toHaveValue(THIRD.group_id);
  expect(openedGroups()).not.toContain(OWN.group_id);
});

/** The group list and every page and board read of one visit, once its board has been asked for. */
async function visitReads(kind: typeof KINDS[number], opens?: string | null) {
  vi.clearAllMocks();
  localStorage.clear();
  serve(opens);
  visit();
  const view = mount(kind);
  await waitFor(() => expect(boardGroups()).toHaveLength(1));
  expect(await selector()).toHaveValue(EMPTY.group_id);
  const asked = reads();
  view.unmount();
  return asked;
}

it.each(KINDS)("asks a %s benchmark nothing more when the first group has the results, or none has", async (kind) => {
  const before = await visitReads(kind);
  expect(await visitReads(kind, EMPTY.group_id)).toEqual(before);
  expect(await visitReads(kind, null)).toEqual(before);
});

it("stays on the opened group when a later list names another", async () => {
  serve(OWN.group_id);
  visit();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  mount("custom", client);
  await waitFor(() => expect(boardGroups()).toEqual([OWN.group_id]));
  serve(EMPTY.group_id);
  await act(async () => { await client.invalidateQueries(); });
  expect(listReads().length).toBeGreaterThan(1);
  expect(await selector()).toHaveValue(OWN.group_id);
  expect(openedGroups()).not.toContain(EMPTY.group_id);
});

it.each(KINDS)("stays on a %s benchmark's first group when results land in another after a list that named none", async (kind) => {
  serve(null);
  visit();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  mount(kind, client);
  await waitFor(() => expect(boardGroups()).toEqual([EMPTY.group_id]));
  serve(OWN.group_id);
  await act(async () => { await client.invalidateQueries(); });
  expect(listReads().length).toBeGreaterThan(1);
  expect(await selector()).toHaveValue(EMPTY.group_id);
  expect(openedGroups()).not.toContain(OWN.group_id);
});

/** Leave a visit whose list named no group, then open the page again once another group has results. */
async function returnAfterResults(staleTime: number) {
  serve(null);
  visit();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime } } });
  const last = mount("custom", client);
  await waitFor(() => expect(boardGroups()).toEqual([EMPTY.group_id]));
  last.unmount();
  serve(OWN.group_id);
  mount("custom", client);
  return client;
}

it("opens the group a new visit's own list names, not what a stale list left", async () => {
  await returnAfterResults(0);
  await waitFor(async () => expect(await selector()).toHaveValue(OWN.group_id));
});

it("lets a list still fresh from the last visit decide, so a later one moves no reader", async () => {
  const client = await returnAfterResults(30_000);
  expect(await selector()).toHaveValue(EMPTY.group_id);
  expect(listReads()).toHaveLength(1);
  await act(async () => { await client.invalidateQueries(); });
  expect(listReads().length).toBeGreaterThan(1);
  expect(await selector()).toHaveValue(EMPTY.group_id);
});

it("opens the next group named once the opened one is gone from the list", async () => {
  serve(OWN.group_id);
  visit();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  mount("custom", client);
  await waitFor(() => expect(boardGroups()).toEqual([OWN.group_id]));
  serve(THIRD.group_id, [EMPTY, THIRD]);
  await act(async () => { await client.invalidateQueries(); });
  await waitFor(async () => expect(await selector()).toHaveValue(THIRD.group_id));
  serve(null, [EMPTY]);
  await act(async () => { await client.invalidateQueries(); });
  await waitFor(async () => expect(await selector()).toHaveValue(EMPTY.group_id));
  expect(screen.queryByRole("button", { name: "Show available groups" })).not.toBeInTheDocument();
});

it.each(KINDS)("opens the only %s group, which its list need not name", async (kind) => {
  serve(null, [OWN]);
  visit();
  mount(kind);
  await waitFor(() => expect(boardGroups()).toEqual([OWN.group_id]));
  expect(await selector()).toHaveValue(OWN.group_id);
});

/** One visit on *opens* or the first group, then the list as another session left it. */
async function relist(kind: typeof KINDS[number], opens: string | null, groups: typeof GROUPS, next: string | null) {
  serve(opens);
  visit();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  mount(kind, client);
  await waitFor(() => expect(boardGroups()).toEqual([EMPTY.group_id]));
  serve(next, groups);
  await act(async () => { await client.invalidateQueries(); });
}

it.each(KINDS.flatMap((kind) => [[kind, EMPTY.group_id], [kind, null]] as const))("opens the %s group named once the first one is gone, having opened it for %s", async (kind, opens) => {
  await relist(kind, opens, [OWN, THIRD], THIRD.group_id);
  await waitFor(async () => expect(await selector()).toHaveValue(THIRD.group_id));
  expect(boardGroups()).not.toContain(OWN.group_id);
});

it.each(KINDS)("stays on the %s group it opened when another is listed before it", async (kind) => {
  await relist(kind, EMPTY.group_id, [THIRD, EMPTY, OWN], THIRD.group_id);
  expect(listReads().length).toBeGreaterThan(1);
  expect(await selector()).toHaveValue(EMPTY.group_id);
  expect(boardGroups()).not.toContain(THIRD.group_id);
});

it.each([["REST", false], ["Zero", true]] as const)("asks %s for no second page when the group it opened becomes the first listed", async (_source, zero) => {
  const replica = pageReplica((args) => pageRow(args, { total: 81, calculation: args.groupId ? 2 : 1 }));
  if (zero) { vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test"); synced.zero = replica; }
  serve(OWN.group_id);
  visit();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  mount("custom", client);
  await waitFor(() => expect(boardGroups()).toEqual([OWN.group_id]));
  /** The pages and boards asked for so far, over REST and from the replica. */
  const pages = () => [openedGroups().length, replica.requests.length, boardGroups().length];
  const before = pages();
  serve(OWN.group_id, [OWN, THIRD]);
  await act(async () => { await client.invalidateQueries({ predicate: (query) => query.queryKey.includes("groups-summary") }); });
  expect(listReads()).toHaveLength(2);
  expect(within(await selector()).getAllByRole("option").map((option) => option.getAttribute("value"))).toEqual([OWN.group_id, THIRD.group_id]);
  expect(await selector()).toHaveValue(OWN.group_id);
  expect(pages()).toEqual(before);
});

it("returns to the opened group on Back, whatever got results meanwhile", async () => {
  serve(OWN.group_id);
  visit();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  mount("custom", client);
  await waitFor(() => expect(saved()).toMatchObject({ group_id: OWN.group_id, opened: true }));
  await userEvent.setup().selectOptions(await selector(), THIRD.group_id);
  await waitFor(() => expect(saved()).toMatchObject({ group_id: THIRD.group_id }));
  serve(EMPTY.group_id);
  await act(async () => { await client.invalidateQueries(); });
  await act(async () => { window.history.back(); await new Promise((done) => window.addEventListener("popstate", done, { once: true })); });
  expect(await selector()).toHaveValue(OWN.group_id);
  await waitFor(() => expect(saved()).toMatchObject({ group_id: OWN.group_id, opened: true }));
});

it("goes to the first group left when its reader deletes the first one, reading no page of it", async () => {
  const next = { ...OWN, group_id: "44444444-0000-4000-8000-000000000004", name: "Group 4" };
  serve(OWN.group_id, [OWN, next, THIRD]);
  visit();
  const user = userEvent.setup();
  mount("dataset");
  await waitFor(() => expect(boardGroups()).toEqual([OWN.group_id]));
  await user.click(screen.getByRole("button", { name: "Delete group" }));
  const before = openedGroups().length;
  serve(THIRD.group_id, [next, THIRD]);
  await user.click(screen.getByRole("button", { name: `Delete “${OWN.name}”` }));
  await waitFor(async () => expect(await selector()).toHaveValue(next.group_id));
  expect(openedGroups().slice(before)).not.toContain(OWN.group_id);
});

it("reads no page of an opened group its reader has just deleted", async () => {
  serve(OWN.group_id);
  visit();
  const user = userEvent.setup();
  mount("dataset");
  await waitFor(() => expect(boardGroups()).toEqual([OWN.group_id]));
  await user.click(screen.getByRole("button", { name: "Delete group" }));
  const before = openedGroups().length;
  // The list the page still holds names the deleted group until its next read.
  await user.click(screen.getByRole("button", { name: `Delete “${OWN.name}”` }));
  await waitFor(async () => expect(await selector()).toHaveValue(EMPTY.group_id));
  expect(openedGroups().slice(before)).not.toContain(OWN.group_id);
});

it("opens the named group from Zero with one list read and no other group's REST page", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  serve(OWN.group_id);
  visit();
  // Each group's row was calculated at its own time, as production's are.
  const replica = pageReplica((args) => pageRow(args, { total: 81, calculation: args.groupId ? 2 : 1 }));
  synced.zero = replica;
  mount("custom");
  await waitFor(() => expect(boardGroups()).toEqual([OWN.group_id]));
  expect(await selector()).toHaveValue(OWN.group_id);
  expect(replica.requests.at(-1)).toMatchObject({ groupId: OWN.group_id });
  expect(openedGroups()).toEqual([]);
  expect(listReads()).toHaveLength(1);
});

it.each(KINDS)("asks Zero for nothing new when a %s benchmark's first group has the results", async (kind) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  /** Every page the replica was asked for in one visit. */
  const asked = async (opens?: string) => {
    const replica = pageReplica((args) => pageRow(args, { total: 81 }));
    synced.zero = replica;
    await visitReads(kind, opens);
    return replica.requests;
  };
  expect(await asked(EMPTY.group_id)).toEqual(await asked());
});

/** The rows Analyze last saved for Task QA. */
const saved = () => JSON.parse(localStorage.getItem(`ge.task-qa-analyze:${getSnapshot().userId}:${FIRST}`) ?? "null");

it("leaves the handoff of a first group with results as it was", async () => {
  serve(EMPTY.group_id);
  visit();
  mount("custom");
  await waitFor(() => expect(saved()).toMatchObject({ group_id: EMPTY.group_id }));
  expect(saved()).not.toHaveProperty("opened");
});

it("marks the Task QA handoff of a group no one chose, and no other", async () => {
  serve(OWN.group_id);
  visit();
  mount("custom");
  await waitFor(() => expect(saved()).toMatchObject({ group_id: OWN.group_id, partition_id: groupPage.partition_id, opened: true }));
  await userEvent.setup().selectOptions(await selector(), THIRD.group_id);
  await waitFor(() => expect(saved()).toMatchObject({ group_id: THIRD.group_id }));
  expect(saved()).not.toHaveProperty("opened");
});
