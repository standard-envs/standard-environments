import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as statusApi from "@/data/refinement-status-client";
import * as identityStore from "@/lib/identity-store";

import { ConfiguredCatalogBrowser, EvalPlannerCatalog } from "./eval-planner-catalog";

const USER = identityStore.PRESETS.contributor.userId;
const UNAVAILABLE = "Refinement is unavailable. Try again later.";

type Answer = { status?: number; body: unknown };
type RecordedCall = { path: string; params: Record<string, string>; signal: AbortSignal | null | undefined };

/** Representative catalog counts matching `catalog.py` `load_catalog()`. */
function counts(over: Record<string, number> = {}) {
  return {
    total_indexed: 120,
    emulators: 2,
    fake_apps: 14,
    app_libraries: 8,
    sim_tools: 80,
    sim_tool_providers: 12,
    local_utilities: 6,
    local_connectors: 4,
    collections: 2,
    external_connectors: 3,
    provenance_only: 1,
    gyms: 5,
    conflict_providers: 4,
    ...over,
  };
}

/** One catalog entry matching `catalog.py` `_normalize_entry()` / `sim_tool_groups`. */
function rawItem(over: Record<string, unknown> = {}) {
  return {
    id: "fullsend",
    name: "fullsend",
    source: "mcp_servers",
    kind: "emulator",
    tier: "emulator",
    suite: "fullsend",
    backend: "simulation",
    runnable: "full_source",
    local_simulation: true,
    borrow_schema_only: false,
    description: "Standalone Git, PR, and Actions forge.",
    interfaces: ["HTTP", "Git"],
    storage: "SQLite",
    requires: null,
    providers: ["github", "git"],
    action_count: null,
    path: "examples/mcp-servers/fullsend",
    ...over,
  };
}

/** One catalog summary envelope matching `service/eval_planner.py`. */
function catalogEnvelope(overCounts: Record<string, number> = {}): Answer {
  return {
    body: {
      format: 1,
      catalog: {
        counts: counts(overCounts),
        emulators: [],
        fake_apps: [],
        local_utilities: [],
        collections: [],
        external_connectors: [],
        provenance_only: [],
        sim_tool_groups_top: [],
        gyms: [],
        conflicts: {},
        by_provider: {},
        scope: { tracks: [], presets: [] },
      },
    },
  };
}

/** One search envelope matching `service/eval_planner.py`. */
function searchEnvelope(
  items: unknown[],
  over: Partial<{
    query: string;
    tier: string;
    backend: string;
    offset: number;
    limit: number;
    has_more: boolean;
    total_matches: number;
    returned: number;
  }> = {},
): Answer {
  return {
    body: {
      format: 1,
      search: {
        query: "",
        tier: "all",
        backend: "all",
        offset: 0,
        limit: 60,
        has_more: false,
        total_matches: items.length,
        returned: items.length,
        counts: counts(),
        items,
        ...over,
      },
    },
  };
}

/** Stub fetch for `/refinement/eval-planner/catalog` and `/catalog/search`. */
function stubPlannerApi(handlers: {
  catalog?: () => Answer | Promise<Answer>;
  search?: (params: URLSearchParams) => Answer | Promise<Answer>;
}) {
  const catalogCalls: RecordedCall[] = [];
  const searchCalls: RecordedCall[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      if ((init?.method ?? "GET") !== "GET") {
        throw new Error(`unexpected method ${init?.method}`);
      }
      const record: RecordedCall = {
        path: url.pathname,
        params: Object.fromEntries(url.searchParams.entries()),
        signal: init?.signal,
      };
      if (url.pathname.endsWith("/refinement/eval-planner/catalog/search")) {
        searchCalls.push(record);
        const answer = await (handlers.search?.(url.searchParams) ?? searchEnvelope([rawItem()]));
        return new Response(JSON.stringify(answer.body), { status: answer.status ?? 200 });
      }
      if (url.pathname.endsWith("/refinement/eval-planner/catalog")) {
        catalogCalls.push(record);
        const answer = await (handlers.catalog?.() ?? catalogEnvelope());
        return new Response(JSON.stringify(answer.body), { status: answer.status ?? 200 });
      }
      throw new Error(`unexpected fetch ${url.pathname}`);
    }),
  );
  return { catalogCalls, searchCalls };
}

/** Mount the component inside a fresh React Query client with retries off. */
function renderCatalog() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  /** Query provider wrapper for this test mount. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, ...render(<EvalPlannerCatalog userId={USER} />, { wrapper: Wrapper }) };
}

beforeEach(() => {
  vi.spyOn(statusApi, "fetchRefinementStatus").mockResolvedValue({ configured: true });
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("renders catalog tiles, counts, chips, and native aria-pressed filter groups", async () => {
  const api = stubPlannerApi({
    catalog: () => catalogEnvelope(),
    search: () =>
      searchEnvelope([
        rawItem(),
        rawItem({
          id: "mimo:slack",
          name: "slack_* (12 MiMo SQLite tools)",
          kind: "tool_group",
          tier: "sim_tool",
          suite: "mimo",
          backend: "simulation",
          description: "12 offline MiMo SQLite simulation tool(s) for slack.",
          interfaces: ["MCP", "HTTP", "SQLite"],
          storage: "SQLite",
          requires: "mimo-wrapper",
          tool_count: 12,
          action_count: null,
          path: "examples/mcp-servers/slack_post",
        }),
        rawItem({
          id: "slack",
          name: "slack",
          kind: "app",
          tier: "app_library",
          suite: "automationbench",
          description: "Offline Slack actions over WorldState.",
          interfaces: ["Python", "WorldState"],
          storage: "WorldState",
          action_count: 25,
          path: "examples/mcp-servers/slack",
        }),
      ]),
  });

  renderCatalog();
  const list = await screen.findByRole("list", { name: "Catalog entries" });
  expect(within(list).getAllByRole("listitem")).toHaveLength(3);
  expect(within(list).getByText("fullsend")).toBeVisible();
  expect(within(list).getByText("mimo:slack")).toBeVisible();
  expect(within(list).getByText("slack_* (12 MiMo SQLite tools)")).toBeVisible();
  expect(within(list).getByText("12 tools")).toBeVisible();
  expect(within(list).getByText("needs mimo-wrapper")).toBeVisible();
  expect(within(list).getByText("25 actions")).toBeVisible();
  expect(within(list).getByText("examples/mcp-servers/fullsend")).toBeVisible();

  expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
  const tierGroup = screen.getByRole("group", { name: "Tier" });
  const backendGroup = screen.getByRole("group", { name: "Backend" });
  expect(within(tierGroup).getByRole("button", { name: /All/ })).toHaveAttribute("aria-pressed", "true");
  expect(within(tierGroup).getByRole("button", { name: /Full Emulators/ })).toHaveTextContent("2");
  expect(within(backendGroup).getByRole("button", { name: "All" })).toHaveAttribute("aria-pressed", "true");
  expect(api.catalogCalls[0]?.signal).toBeInstanceOf(AbortSignal);
  expect(api.searchCalls[0]?.signal).toBeInstanceOf(AbortSignal);
});

it("filters by tier and backend pills and commits search on Enter, blur, and clear", async () => {
  const api = stubPlannerApi({
    search: (params) =>
      searchEnvelope([rawItem()], {
        query: params.get("q") ?? "",
        tier: params.get("tier") ?? "all",
        backend: params.get("backend") ?? "all",
        offset: Number(params.get("offset") ?? 0),
      }),
  });

  renderCatalog();
  await screen.findByRole("list", { name: "Catalog entries" });
  const user = userEvent.setup();

  const tierGroup = screen.getByRole("group", { name: "Tier" });
  await user.click(within(tierGroup).getByRole("button", { name: /External/ }));
  await waitFor(() =>
    expect(api.searchCalls.at(-1)?.params).toMatchObject({ tier: "external_connector", backend: "all", offset: "0" }),
  );
  expect(within(tierGroup).getByRole("button", { name: /External/ })).toHaveAttribute("aria-pressed", "true");
  expect(within(tierGroup).getByRole("button", { name: /All/ })).toHaveAttribute("aria-pressed", "false");

  const backendGroup = screen.getByRole("group", { name: "Backend" });
  await user.click(within(backendGroup).getByRole("button", { name: "External" }));
  await waitFor(() =>
    expect(api.searchCalls.at(-1)?.params).toMatchObject({
      tier: "external_connector",
      backend: "external",
      offset: "0",
    }),
  );

  const search = screen.getByRole("searchbox", { name: "Search catalog" });
  await user.type(search, "  slack  ");
  await user.keyboard("{Enter}");
  await waitFor(() => expect(api.searchCalls.at(-1)?.params).toMatchObject({ q: "slack", offset: "0" }));

  await user.clear(search);
  await waitFor(() => expect(api.searchCalls.at(-1)?.params).not.toHaveProperty("q"));

  await user.type(search, "linear");
  await user.tab();
  await waitFor(() => expect(api.searchCalls.at(-1)?.params).toMatchObject({ q: "linear", offset: "0" }));
});

it.each([false, true])("preserves rows and retries the failed page (counts unavailable: %s)", async (failCounts) => {
  let failSecondPage = true;
  const api = stubPlannerApi({
    catalog: () => failCounts && failSecondPage
      ? { status: 503, body: { detail: UNAVAILABLE } }
      : catalogEnvelope(),
    search: (params) => {
      const offset = Number(params.get("offset") ?? 0);
      if (offset === 0) {
        return searchEnvelope([rawItem({ id: "fullsend", name: "fullsend" })], {
          offset: 0,
          limit: 60,
          returned: 1,
          total_matches: 2,
          has_more: true,
        });
      }
      if (failSecondPage) {
        return { status: 503, body: { detail: UNAVAILABLE } };
      }
      return searchEnvelope(
        [
          rawItem({
            id: "pome",
            name: "pome",
            suite: "pome",
            description: "Local Linear GraphQL/SQLite emulator.",
            path: "examples/mcp-servers/pome",
          }),
        ],
        {
          offset: 1,
          limit: 60,
          returned: 1,
          total_matches: 2,
          has_more: false,
        },
      );
    },
  });

  renderCatalog();
  const list = await screen.findByRole("list", { name: "Catalog entries" });
  expect(within(list).getByText("fullsend")).toBeVisible();

  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Show more" }));
  await waitFor(() =>
    expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument(),
  );
  expect(screen.getAllByRole("alert")).toHaveLength(1);
  expect(await screen.findByText(UNAVAILABLE)).toBeVisible();
  expect(within(screen.getByRole("list", { name: "Catalog entries" })).getByText("fullsend")).toBeVisible();
  expect(api.searchCalls.at(-1)?.params).toMatchObject({ offset: "1", limit: "60" });

  failSecondPage = false;
  const retryCallsBefore = api.searchCalls.length;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() =>
    expect(within(screen.getByRole("list", { name: "Catalog entries" })).getByText("pome")).toBeVisible(),
  );
  expect(api.searchCalls.slice(retryCallsBefore).map((call) => call.params.offset)).toEqual(["1"]);
  expect(api.catalogCalls).toHaveLength(failCounts ? 2 : 1);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(api.searchCalls.at(-1)?.signal).toBeInstanceOf(AbortSignal);
  expect(within(screen.getByRole("list", { name: "Catalog entries" })).getByText("fullsend")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
});

it("shows 503 unavailable on initial failure, recovers on retry, and preserves items on refresh or catalog errors", async () => {
  let searchAnswer: Answer = { status: 503, body: { detail: UNAVAILABLE } };
  let catalogAnswer: Answer = { status: 503, body: { detail: UNAVAILABLE } };
  stubPlannerApi({
    catalog: () => catalogAnswer,
    search: () => searchAnswer,
  });

  const { client } = renderCatalog();
  expect(await screen.findByText(UNAVAILABLE)).toBeVisible();
  expect(screen.getAllByText(UNAVAILABLE)).toHaveLength(1);
  expect(screen.queryByText("No catalog entries match.")).not.toBeInTheDocument();

  searchAnswer = searchEnvelope([rawItem({ id: "fullsend" })]);
  catalogAnswer = catalogEnvelope();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() =>
    expect(within(screen.getByRole("list", { name: "Catalog entries" })).getByText("fullsend")).toBeVisible(),
  );
  expect(screen.queryByText(UNAVAILABLE)).not.toBeInTheDocument();
  expect(within(screen.getByRole("group", { name: "Tier" })).getByRole("button", { name: /Full Emulators/ })).toHaveTextContent("2");

  searchAnswer = { status: 503, body: { detail: UNAVAILABLE } };
  await client.refetchQueries({ queryKey: ["eval-planner-catalog-search", USER] });
  expect(await screen.findByText(UNAVAILABLE)).toBeVisible();
  expect(within(screen.getByRole("list", { name: "Catalog entries" })).getByText("fullsend")).toBeVisible();

  catalogAnswer = { status: 500, body: { detail: "Counts failed" } };
  await client.refetchQueries({ queryKey: ["eval-planner-catalog", USER] });
  expect(await screen.findByText("Could not load catalog counts.")).toBeVisible();
  expect(screen.getAllByRole("alert")).toHaveLength(2);
  expect(screen.getByText("fullsend")).toBeVisible();

  catalogAnswer = { status: 503, body: { detail: UNAVAILABLE } };
  await client.refetchQueries({ queryKey: ["eval-planner-catalog", USER] });
  await waitFor(() => expect(screen.queryByText("Could not load catalog counts.")).not.toBeInTheDocument());
  expect(screen.getAllByRole("alert")).toHaveLength(1);
  expect(screen.getByText("fullsend")).toBeVisible();
  searchAnswer = searchEnvelope([rawItem({ id: "pome" })]);
  catalogAnswer = catalogEnvelope({ emulators: 3 });
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("pome")).toBeVisible();
  expect(screen.getByRole("button", { name: /Full Emulators/ })).toHaveTextContent("3");
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("preserves degraded object rows, alerts on non-object rows, and pages by raw count", async () => {
  const api = stubPlannerApi({
    catalog: () => ({
      body: {
        format: 1,
        catalog: { counts: { total_indexed: 3, emulators: 2 } },
      },
    }),
    search: (params) => {
      const offset = Number(params.get("offset") ?? 0);
      if (offset === 0) {
        return {
          body: {
            format: 1,
            search: {
              offset: 0,
              limit: 60,
              has_more: true,
              total_matches: 3,
              items: [
                {
                  id: "fullsend",
                  tier: "emulator",
                  path: null,
                  description: null,
                  storage: null,
                  interfaces: null,
                },
                { tier: "emulator" },
                "not-an-object",
              ],
            },
          },
        };
      }
      return {
        body: {
          format: 1,
          search: {
            offset: 3,
            limit: 60,
            has_more: false,
            total_matches: 3,
            items: [rawItem({ id: "pome", suite: "pome", path: "examples/mcp-servers/pome" })],
          },
        },
      };
    },
  });

  const errorSpy = vi.spyOn(console, "error").mockImplementation(() => undefined);
  renderCatalog();
  const list = await screen.findByRole("list", { name: "Catalog entries" });
  expect(within(list).getAllByRole("listitem")).toHaveLength(2);
  expect(within(list).getByText("fullsend")).toBeVisible();
  expect(within(list).getByText("Unknown entry")).toBeVisible();
  expect(await screen.findByText("1 catalog entry could not be displayed.")).toBeVisible();
  expect(within(screen.getByRole("group", { name: "Tier" })).getByRole("button", { name: /Full Emulators/ })).toHaveTextContent("2");

  const firstTile = within(list).getAllByRole("listitem")[0]!;
  expect(firstTile.querySelectorAll("span.font-mono.text-faint")).toHaveLength(0);

  await userEvent.click(screen.getByRole("button", { name: "Show more" }));
  await waitFor(() => expect(within(list).getByText("pome")).toBeVisible());
  expect(api.searchCalls.at(-1)?.params).toMatchObject({ offset: "3" });
  expect(errorSpy).not.toHaveBeenCalled();
});

it("fails immediately on 503 even with a default QueryClient retry setting", async () => {
  const api = stubPlannerApi({
    catalog: () => ({ status: 503, body: { detail: UNAVAILABLE } }),
    search: () => ({ status: 503, body: { detail: UNAVAILABLE } }),
  });
  const client = new QueryClient();
  /** Query provider wrapper using default React Query retry settings. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  render(<EvalPlannerCatalog userId={USER} />, { wrapper: Wrapper });
  expect(await screen.findByText(UNAVAILABLE)).toBeVisible();
  await waitFor(() => {
    expect(client.getQueryState(["eval-planner-catalog", USER])?.status).toBe("error");
    const search = client.getQueryCache().find({ queryKey: ["eval-planner-catalog-search", USER], exact: false });
    expect(search?.state.status).toBe("error");
  }, { timeout: 500 });
  expect(api.catalogCalls).toHaveLength(1);
  expect(api.searchCalls).toHaveLength(1);
});

it("renders unknown tiers as neutral chips even when they name inherited properties", async () => {
  const tiers = ["constructor", "__proto__", "future_tier"];
  stubPlannerApi({
    search: () => searchEnvelope(tiers.map((tier) => rawItem({ id: " ", name: `Name for ${tier}`, tier }))),
  });
  renderCatalog();
  const list = await screen.findByRole("list", { name: "Catalog entries" });
  for (const tier of tiers) {
    expect(within(list).getByText(tier)).toHaveClass("text-muted");
    expect(within(list).getByText(`Name for ${tier}`)).toHaveClass("font-mono");
  }
});

it("renders repeated interfaces and entries sharing source and id across tiers without duplicate key errors", async () => {
  const errorSpy = vi.spyOn(console, "error").mockImplementation(() => undefined);
  stubPlannerApi({
    search: () =>
      searchEnvelope([
        rawItem({
          id: "github", suite: "fullsend", tier: "emulator",
          path: "examples/mcp-servers/github-emu", interfaces: ["HTTP", "HTTP"],
        }),
        rawItem({ id: "github", suite: "mimo", tier: "sim_tool", path: "examples/mcp-servers/github-tool" }),
      ]),
  });
  renderCatalog();
  const list = await screen.findByRole("list", { name: "Catalog entries" });
  expect(within(list).getAllByRole("listitem")).toHaveLength(2);
  expect(within(within(list).getAllByRole("listitem")[0]!).getAllByText("HTTP")).toHaveLength(2);
  expect(errorSpy).not.toHaveBeenCalled();
});

it("does not read catalog routes while refinement is switched off", async () => {
  vi.mocked(statusApi.fetchRefinementStatus).mockResolvedValue({ configured: false });
  const fetchSpy = vi.fn();
  vi.stubGlobal("fetch", fetchSpy);
  renderCatalog();
  expect(await screen.findByText("Refinement is not switched on yet.")).toBeVisible();
  expect(fetchSpy).not.toHaveBeenCalled();
});

it("draws entry controls only for the results of the current search, and none when standalone", async () => {
  let release!: (answer: Answer) => void;
  stubPlannerApi({ search: (params) => params.get("tier") === "all" ? searchEnvelope([rawItem()]) : new Promise((done) => { release = done; }) });
  const { unmount } = renderCatalog();
  await screen.findByRole("list", { name: "Catalog entries" });
  expect(within(screen.getByRole("list", { name: "Catalog entries" })).queryByRole("button")).toBeNull();
  unmount();

  render(
    <QueryClientProvider client={new QueryClient()}>
      <ConfiguredCatalogBrowser userId={USER} listReady={false} entryAction={(item) => <button type="button">Use {item.catalogId}</button>} />
    </QueryClientProvider>,
  );
  const name = `Use ${rawItem().id}`;
  expect(await screen.findByRole("button", { name })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: /^Full Emulators/ }));
  await screen.findByText("Updating catalog…");
  expect(screen.queryByRole("button", { name })).toBeNull();
  release(searchEnvelope([rawItem()]));
  expect(await screen.findByRole("button", { name })).toBeVisible();
});
