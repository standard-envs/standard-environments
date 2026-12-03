import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as api from "@/data/client";
import * as pluginsApi from "@/data/plugin-settings-client";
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
    useZeroPluginCards: table("cards"),
    useZeroPluginPicks: table("picks"),
    useZeroPluginSettings: table("settings"),
    useZeroPluginRoleSettings: table("roles"),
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
  replica.commit({ cards: [analysis("everyone"), harbor("everyone")], picks: [], settings: [], roles: [] });
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockReturnValue(new Promise(() => {}));
  vi.spyOn(pluginsApi, "fetchHarborChecksPick").mockReturnValue(new Promise(() => {}));
  vi.spyOn(pluginsApi, "fetchPluginRuns").mockResolvedValue([]);
  vi.spyOn(pluginsApi, "fetchPluginConversations").mockResolvedValue([]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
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
