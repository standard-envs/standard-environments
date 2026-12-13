import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { datasetSource } from "@/data/run-groups-client";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource } from "@/lib/live-events.test-support";
import { ZeroReadProvider } from "@/lib/zero-reads";

import { DATASET_ID, GROUP_ID, groupWire } from "./run-groups.test-support";
import { RunGroupsTable } from "./run-groups-table";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

type Listener = (rows: unknown, resultType: string) => void;
// Review finding (callbacks without docstrings), shown invalid for one-statement `act`/`waitFor`/`find` wrappers: each only
// carries the call or assertion on its line, as across web's tests; mocks, hooks and the test case are documented.
/** Every view the fake replica opened. */
const views = vi.hoisted(/** An empty list, made before the mocks that fill it. */ () => [] as { name: string; args: unknown; listener?: Listener }[]);

vi.mock("@rocicorp/zero", /** The real module with a client that records its views. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@rocicorp/zero")>()),
  Zero: class {
    connection = { connect: vi.fn(), state: { current: { name: "connected" }, subscribe: /** The connection never changes. */ () => () => undefined } };
    /** Record each view the page opens, by its query's name and arguments. */
    materialize(request: { query: { queryName: string }; args: unknown }) {
      const view: (typeof views)[number] = { name: request.query.queryName, args: request.args };
      views.push(view);
      return { addListener: /** Keep the listener the test feeds rows to. */ (listener: Listener) => { view.listener = listener; return /** Nothing to unsubscribe. */ () => undefined; }, destroy: /** Nothing to release. */ () => undefined };
    }
    /** Release the fake replica. */
    close() { return Promise.resolve(); }
  },
}));
// The group list's replica rows, as `runGroups.forSource` delivers one finished group.
const replica = vi.hoisted(/** No group rows until the test sets them. */ () => ({ rows: undefined as { groupId: string; summary: unknown }[] | undefined }));
vi.mock("@/lib/zero-reads", /** The real reads, with the group list answered by `replica`. */ async (importOriginal) => ({ ...(await importOriginal<typeof import("@/lib/zero-reads")>()), useZeroRunGroupList: /** The rows the test set. */ () => replica.rows }));

afterEach(/** Put the stubs and both fakes back. */ () => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); views.length = 0; replica.rows = undefined; });

/** The Runs page's group list names each owner from the replica and asks `/identity/names` nothing as it loads. */
it("names a group's owner from a connected replica with no names request", async () => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  installFakeEventSource();
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const fetch = vi.fn(/** A sync token, and an empty page for every other read. */ async (url: RequestInfo | URL) => String(url).endsWith("/sync/token")
    ? Response.json({ token: "sync-jwt" })
    : Response.json({ items: [], total: 0, limit: 50, offset: 0 }));
  vi.stubGlobal("fetch", fetch);
  const summary: Record<string, unknown> = { ...groupWire({ submitted_by: "owner-account" }) };
  delete summary.children;
  delete summary.harbor_aggregates;
  replica.rows = [{ groupId: GROUP_ID, summary: { ...summary, has_nonterminal_child: false, has_analyzable_slots: false } }];

  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><ZeroReadProvider>
    <RunGroupsTable devUserId="dev-contributor" source={datasetSource(DATASET_ID)} />
  </ZeroReadProvider></QueryClientProvider>);
  await waitFor(() => expect(views.some((view) => view.name === "people.names" && view.listener)).toBe(true));
  const names = views.find((view) => view.name === "people.names")!;
  expect(names.args).toEqual({ userIds: ["owner-account"] });
  act(() => names.listener!([{ userId: "owner-account", displayName: "Grace Hopper", role: "contributor" }], "complete"));

  expect(await screen.findByText("Grace Hopper")).toBeVisible();
  expect(fetch.mock.calls.map(/** One requested address. */ ([url]) => String(url)).filter(/** A names request. */ (url) => url.includes("/identity/names"))).toEqual([]);
});
