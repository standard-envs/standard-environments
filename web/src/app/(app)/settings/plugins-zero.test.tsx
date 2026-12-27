import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { Credential } from "@/contracts";
import * as api from "@/data/client";
import * as pluginsApi from "@/data/plugin-settings-client";
import * as namesApi from "@/data/person-names-client";
import * as download from "@/lib/download";
import * as identityStore from "@/lib/identity-store";
import { clearPendingWrites, PENDING_WRITE_MS } from "@/lib/pending-writes";
import { ZERO_PENDING } from "@/lib/zero-connection";

/** The page's URL as Next's router would hold it: push changes it and re-renders readers. */
const nav = vi.hoisted(() => {
  let search = new URLSearchParams();
  const listeners = new Set<() => void>();
  return {
    /** The current query string. */
    search: () => search,
    /** Move to *href* and re-render its readers. */
    go(href: string) {
      search = new URLSearchParams(href.split("?")[1] ?? "");
      listeners.forEach((listener) => listener());
    },
    /** Listen for navigation until unsubscribed. */
    subscribe(listener: () => void) {
      listeners.add(listener);
      return /** Stop listening. */ () => listeners.delete(listener);
    },
  };
});
vi.mock("next/navigation", /** The router over `nav`. */ async () => {
  const { useSyncExternalStore } = await import("react");
  return {
    useSearchParams: () => useSyncExternalStore(nav.subscribe, nav.search),
    useRouter: () => ({ push: nav.go }),
    usePathname: () => "/settings",
  };
});

/** The replica's plugin rows; `commit` shows what a transaction replicated. */
const replica = vi.hoisted(() => {
  let rows: Record<string, unknown> = { cards: [], picks: [], settings: [], roles: [] };
  const listeners = new Set<() => void>();
  return {
    /** Every table's rows as last committed. */
    rows: () => rows,
    /** Show what one transaction replicated: rows, or the pending sentinel before a read answers. */
    commit(next: Record<string, unknown>) {
      rows = { ...rows, ...next };
      listeners.forEach((listener) => listener());
    },
    /** Listen for commits until unsubscribed. */
    subscribe(listener: () => void) {
      listeners.add(listener);
      return /** Stop listening. */ () => listeners.delete(listener);
    },
  };
});
vi.mock("@/lib/zero-reads", /** The plugin row hooks over `replica`. */ async (importOriginal) => {
  const { useSyncExternalStore } = await import("react");
  /** A hook answering one table's rows, re-rendering on each commit. */
  const table = (name: string) => () => useSyncExternalStore(replica.subscribe, () => replica.rows()[name]);
  return {
    ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
    useZeroListChange: /** Read the stored grant generation. */ () => useSyncExternalStore(replica.subscribe, /** The current generation. */ () => replica.rows().listGeneration),
    useZeroPluginCards: table("cards"),
    useZeroPluginPicks: table("picks"),
    useZeroPluginServiceCredentials: table("serviceCredentials"),
    useZeroPluginSettings: table("settings"),
    useZeroPluginRoleSettings: table("roles"),
    /** A page's complete rows, pending sentinel or withdrawal. */
    useZeroPluginConversations: (plugin: string, after: { createdAt: string; id: string } | undefined, enabled: boolean) =>
      useSyncExternalStore(replica.subscribe, /** The selected page while enabled. */ () => enabled ? (replica.rows().conversations as Record<string, unknown> | undefined)?.[JSON.stringify([plugin, after])] : undefined),
    /** A page's complete run rows, pending sentinel or withdrawal. */
    useZeroPluginRuns: (plugin: string, after: { createdAt: string; id: string } | undefined, enabled: boolean) =>
      useSyncExternalStore(replica.subscribe, /** The selected run page while enabled. */ () => enabled ? (replica.rows().runs as Record<string, unknown> | undefined)?.[JSON.stringify([plugin, after])] : undefined),
  };
});

import { Plugins } from "./plugins";

/** The run-analysis card as the API stores it, at one switch. */
const analysis = (launch: string) => ({
  plugin: "run-analysis",
  launch,
  card: {
    plugin: "run-analysis", title: "Run analysis", version: "0.3.0", description: "Explain results.", targets: ["trial"],
    conversational: false, external: false, launch_levels: ["everyone", "admins", "off"], clis: ["codex"], sources: null,
    sign_ins: [], roles: [],
  },
});
/** Harbor checks' stored card, at one switch. */
const harbor = (launch: string) => ({ plugin: "harbor-checks", launch, card: { plugin: "harbor-checks", clis: ["antigravity-cli"] } });
const NOTHING = { agent: null, model: null, credentialId: null, agentOptions: {}, pickedModel: null };

/** The page over a fresh query cache, which a test may fill first. */
function show(client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  render(
    <QueryClientProvider client={client}>
      <Plugins />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  replica.commit({ cards: [analysis("everyone"), harbor("everyone")], picks: [], serviceCredentials: [], settings: [], roles: [], conversations: {}, runs: {}, listGeneration: undefined });
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockReturnValue(new Promise(() => {}));
  vi.spyOn(pluginsApi, "fetchHarborChecksPick").mockReturnValue(new Promise(() => {}));
  vi.spyOn(pluginsApi, "fetchPluginRuns").mockResolvedValue([]);
  vi.spyOn(pluginsApi, "fetchPluginConversations").mockResolvedValue([]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(namesApi, "fetchPersonNames").mockResolvedValue(new Map());
  vi.spyOn(api, "fetchAgentVerdicts").mockReturnValue(new Promise(() => {}));
  identityStore.setIdentity(identityStore.PRESETS.admin);
  nav.go("/settings?section=plugins");
});
afterEach(() => {
  clearPendingWrites();
  vi.restoreAllMocks();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.useRealTimers();
});

it("lists the plugins and Harbor checks from the replica, asking REST for neither", async () => {
  show();

  expect(await screen.findByRole("button", { name: /Run analysis/ })).toHaveTextContent("Everyone");
  expect(screen.getByRole("link", { name: /Harbor checks/ })).toHaveTextContent("Everyone");
  expect(pluginsApi.fetchPluginSettings).not.toHaveBeenCalled();
  expect(pluginsApi.fetchHarborChecksPick).not.toHaveBeenCalled();
});

it("keeps a saved switch on the tile and the reopened card until the replica shows it", async () => {
  const user = userEvent.setup();
  vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue({
    ...NOTHING, plugin: "run-analysis", title: "Run analysis", version: "0.3.0", description: "Explain results.",
    launch: "off", clis: ["codex"], updatedAt: "2026-12-03T12:00:00Z", roles: [],
  });
  nav.go("/settings?section=plugins&plugin=run-analysis");
  show();
  await user.selectOptions(await screen.findByLabelText("Who can launch it"), "off");
  await user.click(screen.getByRole("button", { name: "Save" }));
  await screen.findByText("Saved.");

  // The replica still holds the pre-save rows: neither the tile nor a reopened card may show them.
  await user.click(screen.getByRole("button", { name: "← All plugins" }));
  const tile = screen.getByRole("button", { name: /Run analysis/ });
  expect(within(tile).getByText("Off")).toBeInTheDocument();
  await user.click(tile);
  expect(screen.getByLabelText("Who can launch it")).toHaveValue("off");

  // Once the replica shows the commit the answer is let go, so a later switch shows.
  act(() => replica.commit({ cards: [analysis("off"), harbor("everyone")] }));
  act(() => replica.commit({ cards: [analysis("admins"), harbor("everyone")] }));
  await user.click(screen.getByRole("button", { name: "← All plugins" }));
  expect(screen.getByRole("button", { name: /Run analysis/ })).toHaveTextContent("Admins only");
});

it("keeps a saved Harbor checks switch on the reopened form and tile until the replica shows it", async () => {
  const user = userEvent.setup();
  vi.spyOn(pluginsApi, "saveHarborChecksSettings").mockResolvedValue({
    ...NOTHING, clis: ["antigravity-cli"], gateway: null, launch: "admins",
  });
  nav.go("/settings?section=plugins&plugin=harbor-checks");
  show();
  await user.selectOptions(await screen.findByLabelText("Who can press Harbor checks"), "admins");
  await user.click(screen.getByRole("button", { name: "Save" }));
  await screen.findByRole("group", { name: "How admins' Harbor checks run" });

  act(() => nav.go("/settings?section=plugins"));
  expect(screen.getByRole("link", { name: /Harbor checks/ })).toHaveTextContent("Admins only");
  act(() => nav.go("/settings?section=plugins&plugin=harbor-checks"));
  expect(screen.getByLabelText("Who can press Harbor checks")).toHaveValue("admins");

  act(() => replica.commit({ cards: [analysis("everyone"), harbor("admins")] }));
  act(() => replica.commit({ cards: [analysis("everyone"), harbor("off")] }));
  expect(screen.getByLabelText("Who can press Harbor checks")).toHaveValue("off");
});

it("moves an open card's switch with another admin's, as its pickers move", async () => {
  nav.go("/settings?section=plugins&plugin=run-analysis");
  show();
  expect(await screen.findByLabelText("Who can launch it")).toHaveValue("everyone");

  act(() => replica.commit({ cards: [analysis("admins"), harbor("everyone")] }));

  expect(screen.getByLabelText("Who can launch it")).toHaveValue("admins");
});

it.each(["settings", "roles"])("shows an admin no form until the shared %s rows have answered", async (table) => {
  replica.commit({ [table]: ZERO_PENDING });
  nav.go("/settings?section=plugins&plugin=run-analysis");
  show();
  expect(screen.queryByLabelText("Who can launch it")).not.toBeInTheDocument();

  act(() => replica.commit({ [table]: [] }));

  expect(await screen.findByLabelText("Who can launch it")).toHaveValue("everyone");
});

it("mounts no form from a cached REST answer while the replica has not answered", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["settings", "harbor-checks", identityStore.PRESETS.admin.userId], {
    ...NOTHING, clis: ["antigravity-cli"], gateway: null, launch: "everyone",
  });
  const rows = replica.rows();
  replica.commit({ cards: ZERO_PENDING });
  nav.go("/settings?section=plugins&plugin=harbor-checks");
  show(client);
  expect(screen.queryByLabelText("Who can press Harbor checks")).not.toBeInTheDocument();

  act(() => replica.commit({ cards: rows.cards }));

  expect(await screen.findByLabelText("Who can press Harbor checks")).toHaveValue("everyone");
});

it("keeps a saved card shown when its hold ends before the replica commits or REST answers", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
  vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue({
    ...NOTHING, plugin: "run-analysis", title: "Run analysis", version: "0.3.0", description: "Explain results.",
    launch: "off", clis: ["codex"], updatedAt: "2026-12-03T12:00:00Z", roles: [],
  });
  nav.go("/settings?section=plugins&plugin=run-analysis");
  show();
  await user.selectOptions(await screen.findByLabelText("Who can launch it"), "off");
  await user.click(screen.getByRole("button", { name: "Save" }));
  await screen.findByText("Saved.");
  await user.click(screen.getByRole("button", { name: "← All plugins" }));

  await act(async () => { await vi.advanceTimersByTimeAsync(PENDING_WRITE_MS); });

  expect(pluginsApi.fetchPluginSettings).toHaveBeenCalled();
  expect(within(screen.getByRole("button", { name: /Run analysis/ })).getByText("Off")).toBeInTheDocument();
});

/** The native chat card, with the same manifest fields as the other cards. */
const chat = () => ({ ...analysis("admins"), plugin: "benchmark-builder", card: {
  ...analysis("admins").card, plugin: "benchmark-builder", title: "Benchmark builder", conversational: true,
} });
/** The safe metadata row a conversation publishes, including its stored trace index. */
const conversation = (index = 1) => ({
  sessionId: `11111111-1111-4111-8111-${String(index).padStart(12, "0")}`,
  plugin: "benchmark-builder", ownerId: "22222222-2222-4222-8222-222222222222", status: "idle", agent: "codex", model: "gpt-6",
  createdAt: `2026-12-03T12:00:00.${String(999999 - index).padStart(6, "0")}Z`,
  files: [{ index: 0, path: "sessions/native.jsonl", format: "native", atif_status: "failed", size_bytes: 123 }],
});
/** Open the native chat card with one replica answer per requested cursor. */
function chatRows(pages: Record<string, unknown>) {
  replica.commit({ cards: [chat(), harbor("everyone")], conversations: pages });
  nav.go("/settings?section=plugins&plugin=benchmark-builder");
}

it("renders ready conversation metadata without a history GET and fetches bytes only on download", /** Read summaries first, then download files on demand. */ async () => {
  const row = conversation();
  chatRows({ [JSON.stringify(["benchmark-builder", undefined])]: [row] });
  const blob = new Blob(["trace"]);
  const file = vi.spyOn(pluginsApi, "fetchPluginConversationFile").mockResolvedValue({ filename: "trace.jsonl", blob });
  const archive = vi.spyOn(pluginsApi, "fetchPluginConversationArchive").mockResolvedValue({ filename: "traces.zip", blob });
  const saved = vi.spyOn(download, "saveBlob").mockImplementation(/** Suppress browser downloads. */ () => {});
  const user = userEvent.setup();
  show();

  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(1);
  expect(pluginsApi.fetchPluginConversations).not.toHaveBeenCalled();
  expect(file).not.toHaveBeenCalled();
  expect(archive).not.toHaveBeenCalled();
  await user.click(within(panel).getByRole("button", { name: /gpt-6.*idle/ }));
  expect(within(panel).getByText("ATIF conversion failed")).toBeInTheDocument();
  expect(file).not.toHaveBeenCalled();
  await user.click(within(panel).getByRole("button", { name: row.files[0].path }));
  expect(file).toHaveBeenCalledWith(row.sessionId, { index: 0, path: row.files[0].path, format: "native", atifStatus: "failed", sizeBytes: 123 });
  expect(saved).toHaveBeenCalledWith("trace.jsonl", blob);
  await user.click(within(panel).getByRole("button", { name: "download all (.zip)" }));
  expect(archive).toHaveBeenCalledWith(row.sessionId);
});

it("treats an empty ready conversation page as an answer and waits through pending without REST", /** Keep pending distinct from an empty page. */ async () => {
  const key = JSON.stringify(["benchmark-builder", undefined]);
  chatRows({ [key]: ZERO_PENDING });
  show();
  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  expect(panel).not.toHaveTextContent("No conversations yet.");
  expect(pluginsApi.fetchPluginConversations).not.toHaveBeenCalled();

  act(/** Apply a replica change. */ () => replica.commit({ conversations: { [key]: [] } }));
  expect(panel).toHaveTextContent("No conversations yet.");
  expect(pluginsApi.fetchPluginConversations).not.toHaveBeenCalled();
});

it("pages live conversations cumulatively with the full microsecond cursor and updates earlier rows", /** Keep earlier pages live when another page loads. */ async () => {
  const user = userEvent.setup();
  const first = Array.from({ length: 51 }, /** Build one conversation row. */ (_, index) => conversation(index + 1));
  const after = { createdAt: first[49].createdAt, id: first[49].sessionId };
  const key = JSON.stringify(["benchmark-builder", undefined]);
  const secondKey = JSON.stringify(["benchmark-builder", after]);
  chatRows({ [key]: first, [secondKey]: [first[50], conversation(52)] });
  show();
  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(50);
  expect(panel.querySelector(`[data-analysis-id="${first[50].sessionId}"]`)).toBeNull();
  await user.click(within(panel).getByRole("button", { name: "Load more" }));
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(52);
  expect(within(panel).queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  expect(pluginsApi.fetchPluginConversations).not.toHaveBeenCalled();

  act(/** Apply a replica change. */ () => replica.commit({ conversations: { [key]: [{ ...first[0], status: "failed" }, ...first.slice(1)], [secondKey]: [first[50], conversation(52)] } }));
  expect(panel.querySelector(`[data-analysis-id="${first[0].sessionId}"]`)).toHaveTextContent("failed");
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(52);
});

it("drops withdrawn conversation pages and does not expose a cached REST answer", /** Remove withdrawn history before REST answers. */ async () => {
  const row = conversation();
  const key = JSON.stringify(["benchmark-builder", undefined]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["settings", "plugins", "benchmark-builder", "conversations", identityStore.PRESETS.admin.userId, true, undefined, undefined, undefined], [{ ...row, error: null, files: [] }]);
  chatRows({ [key]: [row] });
  vi.mocked(pluginsApi.fetchPluginConversations).mockReturnValue(new Promise(/** Leave the read pending. */ () => {}));
  show(client);
  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(1);

  act(/** Apply a replica change. */ () => replica.commit({ conversations: { [key]: { zeroReadRevokedAt: 1 } } }));
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(0);
  expect(pluginsApi.fetchPluginConversations).toHaveBeenCalledTimes(1);
  act(/** Apply a replica change. */ () => replica.commit({ conversations: {} }));
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(0);
});

it("uses the exact replica cursor if an older page must fall back to REST", /** Pass the exact boundary to the REST reader. */ async () => {
  const user = userEvent.setup();
  const first = Array.from({ length: 51 }, /** Build one conversation row. */ (_, index) => conversation(index + 1));
  chatRows({ [JSON.stringify(["benchmark-builder", undefined])]: first });
  show();
  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  await user.click(within(panel).getByRole("button", { name: "Load more" }));
  expect(pluginsApi.fetchPluginConversations).toHaveBeenCalledWith("benchmark-builder", {
    limit: 51, cursor: `2026-12-03T12:00:00.999949Z|${first[49].sessionId}`,
  }, expect.anything());
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(50);
});

it("keeps an expanded conversation open while loading another live page", /** Keep the expanded row mounted while paging. */ async () => {
  const user = userEvent.setup();
  const first = Array.from({ length: 51 }, /** Build one conversation row. */ (_, index) => conversation(index + 1));
  const after = { createdAt: first[49].createdAt, id: first[49].sessionId };
  chatRows({ [JSON.stringify(["benchmark-builder", undefined])]: first,
    [JSON.stringify(["benchmark-builder", after])]: [first[50]] });
  show();
  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  const summary = within(panel.querySelector(`[data-analysis-id="${first[0].sessionId}"]`) as HTMLElement).getByRole("button");
  await user.click(summary);
  expect(summary).toHaveAttribute("aria-expanded", "true");
  await user.click(within(panel).getByRole("button", { name: "Load more" }));
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(51);
  expect(panel.querySelector(`[data-analysis-id="${first[0].sessionId}"] button[data-run-summary]`)).toHaveAttribute("aria-expanded", "true");
  expect(within(panel).getByRole("button", { name: first[0].files[0].path })).toBeInTheDocument();
});

it.each([1, 3])("keeps expanded boundary and older rows while %i insertions replace a live cursor", /** Keep moved rows while the replacement loads. */ async (count) => {
  const first = Array.from({ length: 51 }, /** Build one conversation row. */ (_, index) => conversation(index + 1));
  const key = JSON.stringify(["benchmark-builder", undefined]);
  const secondKey = JSON.stringify(["benchmark-builder", { createdAt: first[49].createdAt, id: first[49].sessionId }]);
  const added = Array.from({ length: count }, /** Build a newly inserted row. */ (_, index) => ({ ...conversation(1000 + index), createdAt: `2026-12-03T12:00:01.${String(999999 - index).padStart(6, "0")}Z` }));
  const inserted = [...added, ...first].slice(0, 51);
  const replacementKey = JSON.stringify(["benchmark-builder", { createdAt: first[49 - count].createdAt, id: first[49 - count].sessionId }]);
  chatRows({ [key]: first, [secondKey]: [first[50]] });
  show();
  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  fireEvent.click(within(panel).getByRole("button", { name: "Load more" }));
  const oldRow = panel.querySelector(`[data-analysis-id="${first[50].sessionId}"]`) as HTMLElement;
  const boundaryRow = panel.querySelector(`[data-analysis-id="${first[49].sessionId}"]`) as HTMLElement;
  const boundarySummary = within(boundaryRow).getByRole("button");
  fireEvent.click(boundarySummary);
  const summary = within(oldRow).getByRole("button");
  fireEvent.click(summary);
  summary.focus();

  act(/** Apply a replica change. */ () => replica.commit({ conversations: { [key]: inserted, [secondKey]: [first[50]], [replacementKey]: ZERO_PENDING } }));
  expect(oldRow).toBeInTheDocument();
  expect(boundaryRow).toBeInTheDocument();
  expect(boundarySummary).toHaveAttribute("aria-expanded", "true");
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(51 + count);
  expect(summary).toHaveAttribute("aria-expanded", "true");
  expect(summary).toHaveFocus();

  act(/** Apply a replica change. */ () => replica.commit({ conversations: { [key]: inserted, [replacementKey]: [...first.slice(50 - count, 50), { ...first[50], status: "failed" }] } }));
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(51 + count);
  expect(oldRow).toHaveTextContent("failed");
  expect(boundaryRow).toBeInTheDocument();
  expect(boundarySummary).toHaveAttribute("aria-expanded", "true");
  expect(summary).toHaveAttribute("aria-expanded", "true");
  expect(summary).toHaveFocus();
  expect(within(oldRow).getByRole("button", { name: first[50].files[0].path })).toBeInTheDocument();
  expect(pluginsApi.fetchPluginConversations).not.toHaveBeenCalled();
});

it("keeps an expanded tail row mounted with focus when a live insertion displaces a full two-page window", /** Extend the live window when an insertion pushes out loaded rows. */ async () => {
  const user = userEvent.setup();
  const all = Array.from({ length: 101 }, /** Build one conversation row. */ (_, index) => conversation(index + 1));
  const inserted = { ...conversation(1000), createdAt: "2026-12-03T12:00:02.000000Z" };
  const page1Key = JSON.stringify(["benchmark-builder", undefined]);
  const page2Key = JSON.stringify(["benchmark-builder", { createdAt: all[49].createdAt, id: all[49].sessionId }]);
  const shiftedPage2Key = JSON.stringify(["benchmark-builder", { createdAt: all[48].createdAt, id: all[48].sessionId }]);
  const tailPage3Key = JSON.stringify(["benchmark-builder", { createdAt: all[98].createdAt, id: all[98].sessionId }]);
  chatRows({ [page1Key]: all.slice(0, 51), [page2Key]: all.slice(50, 101) });
  show();

  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(50);
  await user.click(within(panel).getByRole("button", { name: "Load more" }));
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(100);

  const tailRow = panel.querySelector(`[data-analysis-id="${all[99].sessionId}"]`) as HTMLElement;
  const tailSummary = within(tailRow).getByRole("button");
  await user.click(tailSummary);
  tailSummary.focus();
  expect(tailSummary).toHaveAttribute("aria-expanded", "true");

  act(/** Insert a newer row while the replacement pages settle. */ () => replica.commit({
    conversations: {
      [page1Key]: [inserted, ...all.slice(0, 50)],
      [shiftedPage2Key]: all.slice(49, 100),
      [tailPage3Key]: ZERO_PENDING,
    },
  }));
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(101);
  expect(tailRow).toBeInTheDocument();
  expect(tailSummary).toHaveAttribute("aria-expanded", "true");
  expect(tailSummary).toHaveFocus();

  act(/** Resolve the extended tail page from Zero. */ () => replica.commit({
    conversations: {
      [page1Key]: [inserted, ...all.slice(0, 50)],
      [shiftedPage2Key]: all.slice(49, 100),
      [tailPage3Key]: [all[99], all[100]],
    },
  }));
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(101);
  expect(tailRow).toBeInTheDocument();
  expect(tailSummary).toHaveAttribute("aria-expanded", "true");
  expect(tailSummary).toHaveFocus();
  expect(within(panel).getByRole("button", { name: "Load more" })).toBeInTheDocument();
  expect(pluginsApi.fetchPluginConversations).not.toHaveBeenCalled();

  await user.click(within(panel).getByRole("button", { name: "Load more" }));
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(102);
  expect(within(panel).queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
});

it("drops an extended overflow tail page after Zero revocation", /** Never keep an overflow tail across an authority revocation. */ async () => {
  const user = userEvent.setup();
  const all = Array.from({ length: 101 }, /** Build one conversation row. */ (_, index) => conversation(index + 1));
  const inserted = { ...conversation(1000), createdAt: "2026-12-03T12:00:02.000000Z" };
  const page1Key = JSON.stringify(["benchmark-builder", undefined]);
  const page2Key = JSON.stringify(["benchmark-builder", { createdAt: all[49].createdAt, id: all[49].sessionId }]);
  const shiftedPage2Key = JSON.stringify(["benchmark-builder", { createdAt: all[48].createdAt, id: all[48].sessionId }]);
  const tailPage3Key = JSON.stringify(["benchmark-builder", { createdAt: all[98].createdAt, id: all[98].sessionId }]);
  chatRows({ [page1Key]: all.slice(0, 51), [page2Key]: all.slice(50, 101) });
  show();

  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  await user.click(within(panel).getByRole("button", { name: "Load more" }));
  const tailRow = panel.querySelector(`[data-analysis-id="${all[99].sessionId}"]`) as HTMLElement;
  expect(tailRow).toBeInTheDocument();

  vi.mocked(pluginsApi.fetchPluginConversations).mockRejectedValue(new api.ApiRequestError("Forbidden", 403));
  act(/** Revoke the extended overflow tail page. */ () => replica.commit({
    conversations: {
      [page1Key]: [inserted, ...all.slice(0, 50)],
      [shiftedPage2Key]: all.slice(49, 100),
      [tailPage3Key]: { zeroReadRevokedAt: 1 },
    },
  }));
  await waitFor(/** Confirm withdrawn tail row is removed. */ () => expect(tailRow).not.toBeInTheDocument());
  expect(await within(panel).findByRole("alert")).toHaveTextContent("Could not read the conversations.");
});

it.each(["viewer", "role", "allowed role", "list generation", "Zero revocation", "denied REST"])("clears a retained cursor tail after %s changes its authority", /** Clear rows when their authority changes. */ async (change) => {
  const first = Array.from({ length: 51 }, /** Build one conversation row. */ (_, index) => conversation(index + 1));
  const key = JSON.stringify(["benchmark-builder", undefined]);
  const secondKey = JSON.stringify(["benchmark-builder", { createdAt: first[49].createdAt, id: first[49].sessionId }]);
  const inserted = [conversation(0), ...first.slice(0, 50)];
  const replacementKey = JSON.stringify(["benchmark-builder", { createdAt: first[48].createdAt, id: first[48].sessionId }]);
  chatRows({ [key]: first, [secondKey]: [first[50]] });
  show();
  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  fireEvent.click(within(panel).getByRole("button", { name: "Load more" }));
  const oldRow = panel.querySelector(`[data-analysis-id="${first[50].sessionId}"]`) as HTMLElement;
  const boundaryRow = panel.querySelector(`[data-analysis-id="${first[49].sessionId}"]`) as HTMLElement;
  fireEvent.click(within(boundaryRow).getByRole("button"));
  fireEvent.click(within(oldRow).getByRole("button"));
  act(/** Apply a replica change. */ () => replica.commit({ conversations: { [key]: inserted, [replacementKey]: ZERO_PENDING } }));
  expect(oldRow).toBeInTheDocument();
  expect(boundaryRow).toBeInTheDocument();

  vi.mocked(pluginsApi.fetchPluginConversations).mockRejectedValue(new api.ApiRequestError("Forbidden", 403));
  act(/** Change the viewer or read authority. */ () => {
    if (change === "viewer") identityStore.setIdentity({ ...identityStore.PRESETS.admin, userId: "33333333-3333-4333-8333-333333333333" });
    if (change === "role") identityStore.setIdentity(identityStore.PRESETS.contributor);
    if (change === "allowed role") identityStore.setIdentity({ ...identityStore.PRESETS.admin, role: "dev" });
    if (change === "list generation") replica.commit({ listGeneration: 2 });
    if (change === "Zero revocation") replica.commit({ conversations: { [key]: inserted, [replacementKey]: { zeroReadRevokedAt: 1 } } });
    if (change === "denied REST") replica.commit({ conversations: { [key]: inserted } });
  });
  await waitFor(/** Wait for the rendered row state. */ () => expect(oldRow).not.toBeInTheDocument());
  expect(boundaryRow).not.toBeInTheDocument();
});

it.each([
  ["2026-12-03T14:00:00.123456+02:00", "2026-12-03T12:00:00.123456Z"],
  ["2026-12-03T12:00:00.123Z", "2026-12-03T12:00:00.123000Z"],
  ["2026-12-03T12:00:00+00:00", "2026-12-03T12:00:00.000000Z"],
])("normalizes the REST boundary %s when the next page can use Zero", /** Convert a REST timestamp to the Zero cursor. */ async (timestamp, canonical) => {
  const user = userEvent.setup();
  const first = Array.from({ length: 51 }, /** Build one conversation row. */ (_, index) => ({ ...conversation(index + 1), createdAt: timestamp, error: null, files: [] }));
  const after = { createdAt: canonical, id: first[49].sessionId };
  chatRows({ [JSON.stringify(["benchmark-builder", after])]: [conversation(52)] });
  vi.mocked(pluginsApi.fetchPluginConversations).mockResolvedValue(first);
  show();
  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  await user.click(await within(panel).findByRole("button", { name: "Load more" }));
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(51);
  expect(panel.querySelector(`[data-analysis-id="${conversation(52).sessionId}"]`)).toBeInTheDocument();
  expect(pluginsApi.fetchPluginConversations).toHaveBeenCalledTimes(1);
});

it("keeps a noncanonical REST boundary on REST without losing its original precision", /** Keep an unsupported boundary on REST. */ async () => {
  const user = userEvent.setup();
  const timestamp = "2026-12-03T12:00:00.1234567Z";
  const first = Array.from({ length: 51 }, /** Build one conversation row. */ (_, index) => ({ ...conversation(index + 1), createdAt: timestamp, error: null, files: [] }));
  chatRows({});
  vi.mocked(pluginsApi.fetchPluginConversations).mockResolvedValueOnce(first).mockResolvedValueOnce([]);
  show();
  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  await user.click(await within(panel).findByRole("button", { name: "Load more" }));
  expect(pluginsApi.fetchPluginConversations).toHaveBeenNthCalledWith(2, "benchmark-builder", {
    limit: 51, cursor: `${timestamp}|${first[49].sessionId}`,
  }, expect.anything());
});

it("discards a cached history answer when the viewer's permission generation changes", /** Discard the previous authority’s cached rows. */ async () => {
  const row = { ...conversation(), error: null, files: [] };
  chatRows({});
  vi.mocked(pluginsApi.fetchPluginConversations).mockResolvedValueOnce([row]).mockRejectedValueOnce(new api.ApiRequestError("Forbidden", 403));
  show();
  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  await waitFor(/** Wait for the rendered row state. */ () => expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(1));

  act(/** Apply a replica change. */ () => replica.commit({ listGeneration: 2 }));
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(0);
  expect(await within(panel).findByRole("alert")).toHaveTextContent("Could not read the conversations.");
  expect(pluginsApi.fetchPluginConversations).toHaveBeenCalledTimes(2);
});

it("does not render retained REST history data after an authorization refusal", /** Hide retained rows after REST refuses access. */ async () => {
  const row = { ...conversation(), error: null, files: [] };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  chatRows({});
  vi.mocked(pluginsApi.fetchPluginConversations).mockResolvedValueOnce([row]).mockRejectedValueOnce(new api.ApiRequestError("Forbidden", 403));
  show(client);
  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  await waitFor(/** Wait for the rendered row state. */ () => expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(1));
  await act(/** Apply the cache invalidation. */ async () => { await client.invalidateQueries({ queryKey: ["settings", "plugins", "benchmark-builder", "conversations"] }); });
  expect(await within(panel).findByRole("alert")).toHaveTextContent("Could not read the conversations.");
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(0);
});

it("refreshes retained overflow tail rows when checkpoint files change without changing row identity", /** Keep tail file lists and download callbacks fresh. */ async () => {
  const all = Array.from({ length: 101 }, /** Build one conversation row. */ (_, index) => conversation(index + 1));
  const inserted = { ...conversation(1000), createdAt: "2026-12-03T12:00:02.000000Z" };
  const page1Key = JSON.stringify(["benchmark-builder", undefined]);
  const page2Key = JSON.stringify(["benchmark-builder", { createdAt: all[49].createdAt, id: all[49].sessionId }]);
  const shiftedPage2Key = JSON.stringify(["benchmark-builder", { createdAt: all[48].createdAt, id: all[48].sessionId }]);
  const tailPage3Key = JSON.stringify(["benchmark-builder", { createdAt: all[98].createdAt, id: all[98].sessionId }]);
  const updatedTail = {
    ...all[99],
    files: [
      ...all[99].files,
      { index: 1, path: ".claude/sessions/updated-100.atif.json", format: "atif", atif_status: "converted", size_bytes: 256 },
    ],
  };
  chatRows({ [page1Key]: all.slice(0, 51), [page2Key]: all.slice(50, 101) });
  const file = vi.spyOn(pluginsApi, "fetchPluginConversationFile").mockResolvedValue({ filename: "updated-100.atif.json", blob: new Blob(["{}"]) });
  const saved = vi.spyOn(download, "saveBlob").mockImplementation(/** Suppress browser downloads. */ () => {});
  const user = userEvent.setup();
  show();
  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  await user.click(await within(panel).findByRole("button", { name: "Load more" }));
  const tailRow = panel.querySelector(`[data-analysis-id="${all[99].sessionId}"]`) as HTMLElement;
  expect(tailRow).toBeInTheDocument();

  act(/** Update checkpoint files on the tail row without changing id, timestamp, or status. */ () => replica.commit({
    conversations: { [page1Key]: all.slice(0, 51), [page2Key]: [...all.slice(50, 99), updatedTail, all[100]] },
  }));
  act(/** Displace the tail into a pending overflow page so retainedOverflowItems renders it. */ () => replica.commit({
    conversations: {
      [page1Key]: [inserted, ...all.slice(0, 50)],
      [shiftedPage2Key]: all.slice(49, 100),
      [tailPage3Key]: ZERO_PENDING,
    },
  }));
  const retainedTail = panel.querySelector(`[data-analysis-id="${all[99].sessionId}"]`) as HTMLElement;
  await user.click(within(retainedTail).getByRole("button"));
  expect(within(retainedTail).getByText(".claude/sessions/updated-100.atif.json")).toBeInTheDocument();
  await user.click(within(retainedTail).getByRole("button", { name: /updated-100\.atif\.json/i }));
  expect(file).toHaveBeenCalledWith(all[99].sessionId, {
    index: 1,
    path: ".claude/sessions/updated-100.atif.json",
    format: "atif",
    atifStatus: "converted",
    sizeBytes: 256,
  });
  expect(saved).toHaveBeenCalledTimes(1);
});

it("refreshes retained overflow tail rows when only row status changes without changing identity", /** Republish tail status updates before an overflow shift. */ async () => {
  const all = Array.from({ length: 101 }, /** Build one conversation row. */ (_, index) => conversation(index + 1));
  const inserted = { ...conversation(1000), createdAt: "2026-12-03T12:00:02.000000Z" };
  const page1Key = JSON.stringify(["benchmark-builder", undefined]);
  const page2Key = JSON.stringify(["benchmark-builder", { createdAt: all[49].createdAt, id: all[49].sessionId }]);
  const shiftedPage2Key = JSON.stringify(["benchmark-builder", { createdAt: all[48].createdAt, id: all[48].sessionId }]);
  const tailPage3Key = JSON.stringify(["benchmark-builder", { createdAt: all[98].createdAt, id: all[98].sessionId }]);
  const updatedTail = { ...all[99], status: "failed" };
  chatRows({ [page1Key]: all.slice(0, 51), [page2Key]: all.slice(50, 101) });
  const user = userEvent.setup();
  show();

  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  await user.click(await within(panel).findByRole("button", { name: "Load more" }));
  const tailRow = panel.querySelector(`[data-analysis-id="${all[99].sessionId}"]`) as HTMLElement;
  expect(within(tailRow).getByText("idle")).toBeInTheDocument();

  act(/** Update only status on the tail row without changing id, timestamp, or files. */ () => replica.commit({
    conversations: { [page1Key]: all.slice(0, 51), [page2Key]: [...all.slice(50, 99), updatedTail, all[100]] },
  }));
  expect(within(tailRow).getByText("failed")).toBeInTheDocument();

  act(/** Displace the tail into a pending overflow page so retainedOverflowItems renders it. */ () => replica.commit({
    conversations: {
      [page1Key]: [inserted, ...all.slice(0, 50)],
      [shiftedPage2Key]: all.slice(49, 100),
      [tailPage3Key]: ZERO_PENDING,
    },
  }));
  const retainedTail = panel.querySelector(`[data-analysis-id="${all[99].sessionId}"]`) as HTMLElement;
  expect(within(retainedTail).getByText("failed")).toBeInTheDocument();
  expect(within(retainedTail).queryByText("idle")).toBeNull();
});

it("expands past a full live overflow tail on the next Load more click", /** Jump past a full overflow window instead of adding only one page. */ async () => {
  const user = userEvent.setup();
  const all = Array.from({ length: 101 }, /** Build one conversation row. */ (_, index) => conversation(index + 1));
  const inserted50 = Array.from({ length: 50 }, /** Build one newer conversation row. */ (_, index) => ({
    ...conversation(index + 1000),
    createdAt: `2026-12-03T12:00:02.${String(999999 - index).padStart(6, "0")}Z`,
  }));
  const page1Key = JSON.stringify(["benchmark-builder", undefined]);
  const overflowPage2Key = JSON.stringify(["benchmark-builder", { createdAt: inserted50[49].createdAt, id: inserted50[49].sessionId }]);
  const page3Key = JSON.stringify(["benchmark-builder", { createdAt: all[49].createdAt, id: all[49].sessionId }]);
  chatRows({ [page1Key]: all.slice(0, 51) });
  show();

  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(50);

  act(/** Shift the entire initial 50-row tail into a full 50-row overflow window. */ () => replica.commit({
    conversations: {
      [page1Key]: [...inserted50, all[0]],
      [overflowPage2Key]: all.slice(0, 51),
      [page3Key]: [all[50]],
    },
  }));
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(100);
  const loadMore = await within(panel).findByRole("button", { name: "Load more" });

  await user.click(loadMore);
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(101);
  expect(panel.querySelector(`[data-analysis-id="${all[50].sessionId}"]`)).toBeInTheDocument();
  expect(within(panel).queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
});

it("withdraws the displayed tail on history error so stale rows cannot return while overflow is pending", /** Never resurrect pre-error tail rows when overflow awaits Zero. */ async () => {
  const user = userEvent.setup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const all = Array.from({ length: 101 }, /** Build one conversation row. */ (_, index) => conversation(index + 1));
  const inserted = { ...conversation(1000), createdAt: "2026-12-03T12:00:02.000000Z" };
  const page1Key = JSON.stringify(["benchmark-builder", undefined]);
  const shiftedPage2Key = JSON.stringify(["benchmark-builder", { createdAt: all[48].createdAt, id: all[48].sessionId }]);
  const tailPage3Key = JSON.stringify(["benchmark-builder", { createdAt: all[98].createdAt, id: all[98].sessionId }]);
  chatRows({ [page1Key]: all.slice(0, 51) });
  vi.mocked(pluginsApi.fetchPluginConversations)
    .mockResolvedValueOnce(all.slice(50, 101).map(/** Convert replica row to REST shape. */ (row) => ({ ...row, error: null, files: [] })))
    .mockRejectedValueOnce(new api.ApiRequestError("Forbidden", 403));
  show(client);

  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  await user.click(await within(panel).findByRole("button", { name: "Load more" }));
  expect(panel.querySelector(`[data-analysis-id="${all[99].sessionId}"]`)).toBeInTheDocument();

  await act(/** Put the active REST tail into error within the same authority. */ async () => {
    await client.invalidateQueries({ queryKey: ["settings", "plugins", "benchmark-builder", "conversations"] });
  });
  await waitFor(/** Confirm the tail row leaves screen on error. */ () =>
    expect(panel.querySelector(`[data-analysis-id="${all[99].sessionId}"]`)).toBeNull());
  expect(await within(panel).findByRole("alert")).toHaveTextContent("Could not read the conversations.");

  act(/** Shift into a pending overflow page so any non-revoked stale tail would reappear. */ () => replica.commit({
    conversations: {
      [page1Key]: [inserted, ...all.slice(0, 50)],
      [shiftedPage2Key]: all.slice(49, 100),
      [tailPage3Key]: ZERO_PENDING,
    },
  }));
  expect(panel.querySelector(`[data-analysis-id="${all[99].sessionId}"]`)).toBeNull();
});

it("orders equal-timestamp overflow cursors strictly by lowercase session id", /** Retain strictly smaller ids and exclude equal/larger ids on microsecond ties. */ async () => {
  const user = userEvent.setup();
  const tiedAt = "2026-12-03T12:00:00.123456Z";
  const page1 = [
    ...Array.from({ length: 48 }, /** Build one newer conversation row. */ (_, index) => conversation(index + 1)),
    { ...conversation(49), sessionId: "session-eq-50e", createdAt: tiedAt },
    { ...conversation(50), sessionId: "session-eq-50d", createdAt: tiedAt },
    { ...conversation(51), sessionId: "session-eq-50C", createdAt: tiedAt },
  ];
  const page2Extra = [
    ...Array.from({ length: 48 }, /** Build page-2 rows down to tied tail. */ (_, index) => conversation(52 + index)),
    { ...conversation(100), sessionId: "session-eq-50C", createdAt: tiedAt },
    { ...conversation(101), sessionId: "session-eq-50b", createdAt: tiedAt },
    { ...conversation(102), sessionId: "session-eq-50A", createdAt: tiedAt },
  ];
  const inserted = { ...conversation(999), createdAt: "2026-12-03T12:00:02.000000Z" };
  const page1Key = JSON.stringify(["benchmark-builder", undefined]);
  const page2Key = JSON.stringify(["benchmark-builder", { createdAt: tiedAt, id: "session-eq-50d" }]);
  const page3Key = JSON.stringify(["benchmark-builder", { createdAt: tiedAt, id: "session-eq-50b" }]);
  const shiftedPage2Key = JSON.stringify(["benchmark-builder", { createdAt: tiedAt, id: "session-eq-50e" }]);
  const shiftedPage3Key = JSON.stringify(["benchmark-builder", { createdAt: tiedAt, id: "session-eq-50C" }]);
  chatRows({
    [page1Key]: page1,
    [page2Key]: page2Extra,
    [page3Key]: [{ ...conversation(102), sessionId: "session-eq-50A", createdAt: tiedAt }],
  });
  show();

  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  await user.click(await within(panel).findByRole("button", { name: "Load more" }));
  expect(panel.querySelector('[data-analysis-id="session-eq-50d"]')).toBeInTheDocument();
  expect(panel.querySelector('[data-analysis-id="session-eq-50C"]')).toBeInTheDocument();
  expect(panel.querySelector('[data-analysis-id="session-eq-50b"]')).toBeInTheDocument();
  expect(panel.querySelector('[data-analysis-id="session-eq-50A"]')).toBeNull();

  act(/** Shift both page boundaries back onto equal-microsecond ties while overflow awaits Zero. */ () => replica.commit({
    conversations: {
      [page1Key]: [inserted, ...page1.slice(0, 50)],
      [shiftedPage2Key]: [page1[49], ...page2Extra.slice(0, 50)],
      [shiftedPage3Key]: ZERO_PENDING,
    },
  }));
  // Page 1 ends at 50e, page 2 carries 50d..50C (< 50e), and pending page 3 retains 50b (< 50C case-insensitively) without below-floor 50A.
  expect(panel.querySelector('[data-analysis-id="session-eq-50e"]')).toBeInTheDocument();
  expect(panel.querySelector('[data-analysis-id="session-eq-50d"]')).toBeInTheDocument();
  expect(panel.querySelector('[data-analysis-id="session-eq-50C"]')).toBeInTheDocument();
  expect(panel.querySelector('[data-analysis-id="session-eq-50b"]')).toBeInTheDocument();
  expect(panel.querySelector('[data-analysis-id="session-eq-50A"]')).toBeNull();
});

it("keeps the overflow tail after an authority generation bump without row changes", /** Accept settled nextTail under the new authority so later inserts cannot drop the floor row. */ async () => {
  const user = userEvent.setup();
  const all = Array.from({ length: 101 }, /** Build one conversation row. */ (_, index) => conversation(index + 1));
  const inserted = { ...conversation(999), createdAt: "2026-12-03T12:00:02.000000Z" };
  const page1Key = JSON.stringify(["benchmark-builder", undefined]);
  const page2Key = JSON.stringify(["benchmark-builder", { createdAt: all[49].createdAt, id: all[49].sessionId }]);
  const shiftedPage2Key = JSON.stringify(["benchmark-builder", { createdAt: all[48].createdAt, id: all[48].sessionId }]);
  const tailPage3Key = JSON.stringify(["benchmark-builder", { createdAt: all[98].createdAt, id: all[98].sessionId }]);
  chatRows({
    listGeneration: 1,
    [page1Key]: all.slice(0, 51),
    [page2Key]: all.slice(50, 101),
  });
  show();

  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  await user.click(await within(panel).findByRole("button", { name: "Load more" }));
  expect(panel.querySelector(`[data-analysis-id="${all[99].sessionId}"]`)).toBeInTheDocument();

  act(/** Change authority without changing the loaded rows. */ () => replica.commit({ listGeneration: 2 }));
  act(/** Shift the old tail row into a pending overflow page. */ () => replica.commit({
    conversations: {
      [page1Key]: [inserted, ...all.slice(0, 50)],
      [shiftedPage2Key]: all.slice(49, 100),
      [tailPage3Key]: ZERO_PENDING,
    },
  }));
  expect(panel.querySelector(`[data-analysis-id="${all[99].sessionId}"]`)).toBeInTheDocument();
});

/** One Zero plugin run row with microsecond precision. */
const pluginRun = (index = 1, overrides: Record<string, unknown> = {}) => ({
  analysisId: `33333333-3333-4333-8333-${String(index).padStart(12, "0")}`,
  plugin: "run-analysis",
  createdAt: `2026-12-07T12:00:00.${String(999999 - index).padStart(6, "0")}Z`,
  targetKind: "run_group",
  status: "ready",
  producer: "run-analysis@0.23.0",
  model: "openai/gpt-6",
  ownerId: null as string | null,
  ...overrides,
});

/** Open the one-shot run-analysis card with one replica answer per requested cursor. */
function runRows(pages: Record<string, unknown>) {
  replica.commit({ cards: [analysis("everyone"), harbor("everyone")], runs: pages });
  nav.go("/settings?section=plugins&plugin=run-analysis");
}

it("renders ready plugin run summaries without a runs GET and fetches files only on expand and download", /** Read run summaries from Zero; keep files and downloads on REST. */ async () => {
  const shared = pluginRun(1, { ownerId: null });
  const own = pluginRun(2, { targetKind: "refinement", ownerId: identityStore.PRESETS.admin.userId });
  runRows({ [JSON.stringify(["run-analysis", undefined])]: [shared, own] });
  const files = vi.spyOn(pluginsApi, "fetchPluginRunFiles").mockResolvedValue(["result.json"]);
  const blob = new Blob(["{}"]);
  const file = vi.spyOn(pluginsApi, "fetchPluginRunFile").mockResolvedValue({ filename: "result.json", blob });
  const archive = vi.spyOn(pluginsApi, "fetchPluginRunArchive").mockResolvedValue({ filename: "run.zip", blob });
  const saved = vi.spyOn(download, "saveBlob").mockImplementation(/** Suppress browser downloads. */ () => {});
  const user = userEvent.setup();
  show();

  const panel = await screen.findByRole("region", { name: "Recent runs" });
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(2);
  expect(pluginsApi.fetchPluginRuns).not.toHaveBeenCalled();
  expect(files).not.toHaveBeenCalled();
  await user.click(within(panel.querySelector(`[data-analysis-id="${own.analysisId}"]`) as HTMLElement).getByRole("button"));
  expect(files).toHaveBeenCalledWith(own.analysisId, expect.anything());
  expect(within(panel).getByRole("link", { name: "open the report" })).toHaveAttribute("href", `/benchmarks/analyses/${own.analysisId}`);
  await user.click(await within(panel).findByRole("button", { name: "result.json" }));
  expect(file).toHaveBeenCalledWith(own.analysisId, "result.json");
  expect(saved).toHaveBeenCalledWith("result.json", blob);
  await user.click(within(panel).getByRole("button", { name: "download all (.zip)" }));
  expect(archive).toHaveBeenCalledWith(own.analysisId);
});

it("treats an empty ready run page as an answer and waits through pending without REST", /** Keep pending distinct from an empty runs page. */ async () => {
  const key = JSON.stringify(["run-analysis", undefined]);
  runRows({ [key]: ZERO_PENDING });
  show();
  const panel = await screen.findByRole("region", { name: "Recent runs" });
  expect(panel).not.toHaveTextContent("No runs yet.");
  expect(pluginsApi.fetchPluginRuns).not.toHaveBeenCalled();

  act(/** Apply a replica change. */ () => replica.commit({ runs: { [key]: [] } }));
  expect(panel).toHaveTextContent("No runs yet.");
  expect(pluginsApi.fetchPluginRuns).not.toHaveBeenCalled();
});

it("pages live plugin runs cumulatively with the full microsecond cursor and updates earlier rows", /** Keep earlier run pages live while paging. */ async () => {
  const user = userEvent.setup();
  const first = Array.from({ length: 51 }, /** Build one run row. */ (_, index) => pluginRun(index + 1));
  const after = { createdAt: first[49].createdAt, id: first[49].analysisId };
  const key = JSON.stringify(["run-analysis", undefined]);
  const secondKey = JSON.stringify(["run-analysis", after]);
  runRows({ [key]: first, [secondKey]: [first[50], pluginRun(52)] });
  show();

  const panel = await screen.findByRole("region", { name: "Recent runs" });
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(50);
  await user.click(within(panel).getByRole("button", { name: "Load more" }));
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(52);
  expect(within(panel).queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  expect(pluginsApi.fetchPluginRuns).not.toHaveBeenCalled();

  act(/** Apply a live status update to the newest run. */ () => replica.commit({
    runs: { [key]: [{ ...first[0], status: "failed" }, ...first.slice(1)], [secondKey]: [first[50], pluginRun(52)] },
  }));
  expect(panel.querySelector(`[data-analysis-id="${first[0].analysisId}"]`)).toHaveTextContent("failed");
});

it("drops withdrawn run pages without exposing cached REST rows and falls back when a replica row names another owner", /** Guard revocation and foreign ownerId rows. */ async () => {
  const row = pluginRun(1, { ownerId: identityStore.PRESETS.admin.userId });
  const key = JSON.stringify(["run-analysis", undefined]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["settings", "plugins", "run-analysis", "runs", identityStore.PRESETS.admin.userId, true, undefined, undefined, undefined], [
    { analysisId: row.analysisId, targetKind: "run_group", status: "ready", producer: row.producer, model: row.model, error: null, createdAt: row.createdAt },
  ]);
  runRows({ [key]: [row] });
  vi.mocked(pluginsApi.fetchPluginRuns).mockReturnValue(new Promise(/** Leave REST pending. */ () => {}));
  show(client);
  const panel = await screen.findByRole("region", { name: "Recent runs" });
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(1);

  act(/** Revoke the Zero read. */ () => replica.commit({ runs: { [key]: { zeroReadRevokedAt: 1 } } }));
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(0);
  expect(pluginsApi.fetchPluginRuns).toHaveBeenCalledTimes(1);

  act(/** Deliver a stale replica row owned by another user. */ () => replica.commit({
    runs: { [key]: [pluginRun(3, { ownerId: "other-admin" })] },
  }));
  expect(panel.querySelector(`[data-analysis-id="${pluginRun(3).analysisId}"]`)).toBeNull();
});

it("uses the exact microsecond replica cursor if an older run page falls back to REST", /** Pass exact cursor boundary to fetchPluginRuns. */ async () => {
  const user = userEvent.setup();
  const first = Array.from({ length: 51 }, /** Build one run row. */ (_, index) => pluginRun(index + 1));
  runRows({ [JSON.stringify(["run-analysis", undefined])]: first });
  show();

  const panel = await screen.findByRole("region", { name: "Recent runs" });
  await user.click(within(panel).getByRole("button", { name: "Load more" }));
  expect(pluginsApi.fetchPluginRuns).toHaveBeenCalledWith("run-analysis", {
    limit: 51, cursor: `2026-12-07T12:00:00.999949Z|${first[49].analysisId}`,
  }, expect.anything());
});

const REFINEMENT = "workflow-refinement";
const LINEAR_SLOT = { name: "linear", title: "Linear key", provider: "linear", kinds: ["api_key"] };
const OWNER_KEY = "70000000-0000-4000-8000-000000000001";
const NEXT_KEY = "70000000-0000-4000-8000-000000000002";

/** The Workflow refinement card with its declared model role and service slot. */
function workflowRefinement() {
  return {
    plugin: REFINEMENT,
    launch: "everyone",
    card: {
      ...analysis("everyone").card, plugin: REFINEMENT, title: "Workflow refinement", external: true,
      own_picks: true, roles: [{ role: "agent", clis: ["codex"] }], service_credentials: [LINEAR_SLOT],
    },
  };
}

/** The live vault metadata the selector reads, without the secret. */
function linear(id: string, label: string): Credential {
  return {
    id, label, provider: "linear", kind: "api_key", credentialSource: "byo_api_key",
    health: "unknown", usable: true, isDefault: false, createdAt: "2026-12-26T00:00:00Z", hint: "…made",
  };
}

it.each([
  { unavailable: "deleted", credentialId: null },
  { unavailable: "revoked", credentialId: OWNER_KEY },
])("shows a draft clear for a $unavailable Linear key over an untouched model", async ({ credentialId }) => {
  const user = userEvent.setup();
  const who = identityStore.PRESETS.admin.userId;
  replica.commit({
    cards: [workflowRefinement()],
    serviceCredentials: [{ userId: who, plugin: REFINEMENT, slot: "linear", credentialId }],
    picks: [{
      ...NOTHING, userId: who, plugin: REFINEMENT, role: "agent", agent: "codex",
      model: "old-model", pickedModel: "old-model", credentialId: "70000000-0000-4000-8000-000000000003",
      viaGateway: false, updatedAt: Date.parse("2026-12-26"),
    }],
  });
  vi.mocked(api.fetchCredentials).mockResolvedValue([
    linear(NEXT_KEY, "Replacement"),
    { ...linear(OWNER_KEY, "Revoked"), revokedAt: "2026-12-26", usable: false },
    { ...linear("70000000-0000-4000-8000-000000000004", "Model key"), provider: "openai" },
  ]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue({
    ...NOTHING, plugin: REFINEMENT, title: "Workflow refinement", version: "0.2.0", description: "Refine runs.",
    launch: "everyone", clis: ["codex"], updatedAt: null, ownPicks: true, external: true,
    roles: [{ ...NOTHING, role: "agent", clis: ["codex"] }],
    serviceCredentials: [LINEAR_SLOT], serviceCredentialPicks: {},
  });
  nav.go("/settings?section=plugins&plugin=workflow-refinement");
  show();

  const selector = await screen.findByRole("combobox", { name: "Linear key" });
  expect(selector).toHaveValue("unavailable");
  expect(screen.getByText("Choose another key or select None to clear it.")).toBeInTheDocument();
  expect(await within(selector).findByRole("option", { name: "Replacement" })).toBeInTheDocument();
  expect(within(selector).queryByRole("option", { name: "Revoked" })).not.toBeInTheDocument();
  expect(within(selector).queryByRole("option", { name: "Model key" })).not.toBeInTheDocument();
  await user.selectOptions(selector, "");
  expect(selector).toHaveValue("");
  expect(within(selector).queryByRole("option", { name: "Unavailable key" })).not.toBeInTheDocument();
  expect(screen.queryByText("Choose another key or select None to clear it.")).not.toBeInTheDocument();
  expect(save).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(save).toHaveBeenCalledWith(REFINEMENT, { serviceCredentialPicks: { linear: null } });
  expect(await screen.findByText("Saved.")).toBeInTheDocument();
  expect(selector).toHaveValue("");
});

it("drops a Linear draft when the viewer changes while reads are pending and restores each saved choice", async () => {
  const user = userEvent.setup();
  const first = identityStore.PRESETS.admin;
  const second = identityStore.PRESETS.contributor;
  const choices = [
    { userId: first.userId, plugin: REFINEMENT, slot: "linear", credentialId: OWNER_KEY },
    { userId: second.userId, plugin: REFINEMENT, slot: "linear", credentialId: NEXT_KEY },
  ];
  replica.commit({ cards: [workflowRefinement()], serviceCredentials: choices });
  vi.mocked(api.fetchCredentials).mockImplementation(async () => identityStore.getSnapshot().userId === first.userId
    ? [linear(OWNER_KEY, "First viewer's key")] : [linear(NEXT_KEY, "Second viewer's key")]);
  nav.go("/settings?section=plugins&plugin=workflow-refinement");
  show();

  const initial = await screen.findByRole("combobox", { name: "Linear key" });
  await waitFor(() => expect(initial).toHaveValue(OWNER_KEY));
  await user.selectOptions(initial, "");
  expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();

  act(() => {
    replica.commit({ serviceCredentials: ZERO_PENDING });
    identityStore.setIdentity(second);
  });
  expect(screen.queryByRole("combobox", { name: "Linear key" })).not.toBeInTheDocument();
  act(() => replica.commit({ serviceCredentials: choices }));
  const next = await screen.findByRole("combobox", { name: "Linear key" });
  await waitFor(() => expect(next).toHaveValue(NEXT_KEY));
  expect(within(next).queryByRole("option", { name: "First viewer's key" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

  act(() => identityStore.setIdentity(first));
  const restored = await screen.findByRole("combobox", { name: "Linear key" });
  await waitFor(() => expect(restored).toHaveValue(OWNER_KEY));
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
});
