import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { datasetSource } from "@/data/run-groups-client";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource } from "@/lib/live-events.test-support";
import { ZeroReadProvider } from "@/lib/zero-reads";

import { DATASET_ID, GROUP_ID, groupWire } from "./run-groups.test-support";
import { RunGroupsTable } from "./run-groups-table";

type Listener = (rows: unknown, resultType: string) => void;
const views = vi.hoisted(() => [] as { name: string; args: unknown; listener?: Listener }[]);

vi.mock("@rocicorp/zero", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@rocicorp/zero")>()),
  Zero: class {
    connection = { connect: vi.fn(), state: { current: { name: "connected" }, subscribe: /** The connection never changes. */ () => () => undefined } };
    /** Record each view the page opens, by its query's name and arguments. */
    materialize(request: { query: { queryName: string }; args: unknown }) {
      const view: (typeof views)[number] = { name: request.query.queryName, args: request.args };
      views.push(view);
      return { addListener: (listener: Listener) => { view.listener = listener; return () => undefined; }, destroy: () => undefined };
    }
    /** Release the fake replica. */
    close() { return Promise.resolve(); }
  },
}));
// The group list's replica rows, as `runGroups.forSource` delivers one finished group.
const replica = vi.hoisted(() => ({ rows: undefined as { groupId: string; summary: unknown }[] | undefined }));
vi.mock("@/lib/zero-reads", async (importOriginal) => ({ ...(await importOriginal<typeof import("@/lib/zero-reads")>()), useZeroRunGroupList: () => replica.rows }));

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); views.length = 0; replica.rows = undefined; });

/** The Runs page's group list names each owner from the replica and asks `/identity/names` nothing as it loads. */
it("names a group's owner from a connected replica with no names request", async () => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  installFakeEventSource();
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const fetch = vi.fn(async (url: RequestInfo | URL) => String(url).endsWith("/sync/token")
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
  expect(fetch.mock.calls.map(([url]) => String(url)).filter((url) => url.includes("/identity/names"))).toEqual([]);
});
