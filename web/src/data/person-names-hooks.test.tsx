import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, renderHook, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { createQueryClient } from "@/lib/query-client";
import { ZERO_WAIT_DEADLINE_MS } from "@/lib/zero-connection";
import { ZeroReadProvider } from "@/lib/zero-reads";
import { connectTo, resetSync, sync, syncJwt } from "@/lib/zero-reads.test-support";
import { fallbacks, visitFresh } from "@/test/beacons";

import { ApiRequestError } from "./client";
import * as client from "./person-names-client";
import { personNamesKeys, usePersonNames } from "./person-names-hooks";

vi.mock("@/lib/identity", /** The viewer is the fake replica's. */ async () => (await import("@/lib/zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", /** An empty schema. */ async () => (await import("@/lib/zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", /** Queries that echo their arguments. */ async () => (await import("@/lib/zero-reads.test-support")).queriesModule);
vi.mock("@rocicorp/zero", /** A client whose views a test feeds. */ async () => (await import("@/lib/zero-reads.test-support")).zeroModule);

afterEach(/** Real timers and functions, and a fresh fake replica, for each test. */ () => { vi.useRealTimers(); vi.restoreAllMocks(); resetSync(); });

/** A fresh query client around each hook render. */
function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>;
}

/** A fresh query client and the real replica provider over the fake replica. */
function replicaWrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient()}><ZeroReadProvider>{children}</ZeroReadProvider></QueryClientProvider>;
}

/** Give the app a sync URL and a token to connect the fake replica with. */
function stubReplica() {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Every request answers with a sync token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
}

/** The map `fetchPersonNames` returns for the given names. */
function named(...entries: [string, string][]) {
  return new Map(entries.map(/** One account's id and its person. */ ([id, name]) => [id, { name, role: "contributor" as const }]));
}

/** A 403 on a re-read leaves no names: the hook drops the map it kept from earlier answers too. */
it("shows no names once a re-read of them is refused with 403", async () => {
  const queries = createQueryClient();
  vi.spyOn(client, "fetchPersonNames")
    .mockResolvedValueOnce(named(["a", "Alice"]))
    .mockRejectedValueOnce(new ApiRequestError("forbidden", 403));
  const { result } = renderHook(/** The names hook for one account. */ () => usePersonNames(["a"]), {
    wrapper: /** The app's own query client, which drops refused rows. */ ({ children }) => <QueryClientProvider client={queries}>{children}</QueryClientProvider>,
  });
  await waitFor(() => expect(result.current.data?.get("a")?.name).toBe("Alice"));

  await act(() => queries.refetchQueries({ queryKey: personNamesKeys.all }));

  await waitFor(() => expect(result.current.data, "RED-WITNESS a refused re-read leaves no names on screen").toBeUndefined());
});

/** Names already shown stay while a larger id set loads, and the hook is not settled until it arrives. */
it("keeps the names it has while a new set of ids loads", async () => {
  let release: (names: ReturnType<typeof named>) => void = /** Does nothing until the second read replaces it. */ () => undefined;
  const spy = vi
    .spyOn(client, "fetchPersonNames")
    .mockResolvedValueOnce(named(["a", "Alice"]))
    .mockImplementationOnce(/** Hold the second read. */ () => new Promise(/** Keep the resolver for the test to call. */ (resolve) => { release = resolve; }));
  const { result, rerender } = renderHook(/** The names hook, given each render's ids. */ ({ ids }) => usePersonNames(ids), {
    wrapper,
    initialProps: { ids: ["a"] },
  });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));

  rerender({ ids: ["a", "b"] });
  await waitFor(() => expect(spy).toHaveBeenCalledTimes(2));

  expect(result.current.data?.get("a")?.name).toBe("Alice");
  expect(result.current.isSuccess).toBe(false);

  await act(async () => release(named(["a", "Alice"], ["b", "Bob"])));
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(result.current.data?.get("b")?.name).toBe("Bob");
});

/** The hook under test, given the ids a render passes. */
const useNamesFor = ({ ids }: { ids: string[] }) => usePersonNames(ids);

/** With a connected replica the names are its rows: a rename arrives on the open view and REST is never asked. */
it("reads names from a connected replica and follows a rename, with no names request", async () => {
  stubReplica();
  const rest = vi.spyOn(client, "fetchPersonNames");
  const { result, rerender } = renderHook(useNamesFor, { wrapper: replicaWrapper, initialProps: { ids: [] as string[] } });
  await waitFor(() => expect(sync.options).toHaveLength(1));
  expect(sync.queries).toHaveLength(0);

  rerender({ ids: ["b", "a", "a", "gone"] });
  expect(result.current.isSuccess).toBe(false);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ userIds: ["a", "b", "gone"] });
  const unnamed = { userId: "b", displayName: null, role: "lab" };
  act(() => sync.listeners[0]([{ userId: "a", displayName: "Alice", role: "contributor" }, unnamed], "complete"));
  expect(result.current.isSuccess).toBe(true);
  expect(result.current.data).toEqual(new Map([["a", { name: "Alice", role: "contributor" }], ["b", { name: null, role: "lab" }]]));

  act(() => sync.listeners[0]([{ userId: "a", displayName: "Alicia", role: "admin" }, unnamed], "complete"));
  expect(result.current.data?.get("a")).toEqual({ name: "Alicia", role: "admin" });
  expect(rest).not.toHaveBeenCalled();
});

/** A growing id set keeps the replica's names shown, unsettled, until the new set's own complete answer. */
it("keeps the replica's names while a new set of ids waits on it", async () => {
  stubReplica();
  const rest = vi.spyOn(client, "fetchPersonNames");
  const { result, rerender } = renderHook(useNamesFor, { wrapper: replicaWrapper, initialProps: { ids: ["a"] } });
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([{ userId: "a", displayName: "Alice", role: "contributor" }], "complete"));

  rerender({ ids: ["a", "b"] });
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(result.current.data?.get("a")?.name).toBe("Alice");
  expect(result.current.isSuccess).toBe(false);

  act(() => sync.listeners[1]([{ userId: "a", displayName: "Alice", role: "contributor" }, { userId: "b", displayName: "Bob", role: "contributor" }], "complete"));
  expect(result.current.isSuccess).toBe(true);
  expect(result.current.data?.get("b")?.name).toBe("Bob");
  expect(rest).not.toHaveBeenCalled();
});

/** A complete answer with no row, as for ids that are no account, settles the read without asking REST. */
it("settles on the replica's complete empty answer, with no names request", async () => {
  stubReplica();
  const rest = vi.spyOn(client, "fetchPersonNames");
  const { result } = renderHook(useNamesFor, { wrapper: replicaWrapper, initialProps: { ids: ["gone"] } });
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([], "complete"));
  expect(result.current.isSuccess).toBe(true);
  expect(result.current.data).toEqual(new Map());
  expect(rest).not.toHaveBeenCalled();
});

/** A REST map cached for the set asked can be older than what the replica holds, so it waits out a pending replica answer unseen. */
it("shows no cached REST names while the replica's answer is pending", async () => {
  stubReplica();
  const queries = new QueryClient();
  queries.setQueryData(personNamesKeys.of(["a"]), named(["a", "Alice"]));
  render(<QueryClientProvider client={queries}><ZeroReadProvider><Probe ids={["a"]} /></ZeroReadProvider></QueryClientProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(screen.getByTestId("names").textContent).toBe("|false");
  act(() => sync.listeners[0]([{ userId: "a", displayName: "Alicia", role: "contributor" }], "complete"));
  expect(screen.getByTestId("names").textContent).toBe("Alicia|true");
});

/** Move the fake clock on inside React's act, so what a timer changes is rendered before the next step. */
const elapse = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

/** What a names read shows: the names it holds, then whether the set asked is answered. */
function Probe({ ids }: { ids: string[] }) {
  const { data, isSuccess } = usePersonNames(ids);
  return <span data-testid="names">{`${[...(data?.values() ?? [])].map(/** One shown name. */ (person) => person.name).join(",")}|${isSuccess}`}</span>;
}

// Review finding (callbacks without docstrings), shown invalid for one-statement `act`/`waitFor` wrappers: each only
// carries the call or assertion on its line, as across web's tests; test cases and helpers are documented.
/** Render the probe over the fake replica on a stopped clock, and give a way to change its ids and read what it shows. */
function watchNames(ids: string[]) {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  stubReplica();
  const queries = new QueryClient();
  /** The probe for *next* under one query client. */
  const tree = (next: string[]) => <QueryClientProvider client={queries}><ZeroReadProvider><Probe ids={next} /></ZeroReadProvider></QueryClientProvider>;
  const view = render(tree(ids));
  return { ask: /** Show the probe a new set of ids. */ (next: string[]) => view.rerender(tree(next)), shown: /** What the probe renders now. */ () => screen.getByTestId("names").textContent };
}

/** A grown set the replica leaves unanswered goes to REST at the deadline; the names shown stay until REST answers. */
it("reads REST for a grown id set the replica leaves unanswered, keeping the names shown meanwhile", async () => {
  visitFresh("/runs");
  let release: (names: ReturnType<typeof named>) => void = /** Does nothing until the REST mock replaces it. */ () => undefined;
  const rest = vi.spyOn(client, "fetchPersonNames").mockImplementation(/** Hold the REST read until the test releases it. */ () => new Promise(/** Keep the resolver for the test to call. */ (resolve) => { release = resolve; }));
  const { ask, shown } = watchNames(["a"]);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([{ userId: "a", displayName: "Alice", role: "contributor" }], "complete"));

  ask(["a", "b"]);
  await elapse(ZERO_WAIT_DEADLINE_MS);
  expect(rest).toHaveBeenCalledWith(["a", "b"], expect.anything());
  expect(shown()).toBe("Alice|false");

  await act(async () => release(named(["a", "Alice"], ["b", "Bob"])));
  await elapse(100);
  expect(shown()).toBe("Alice,Bob|true");
  expect(fallbacks()).toEqual(["people.names: slow"]);
});

/** Names REST added stay shown when the replica, still silent, offers its older rows for the next set. */
it("keeps REST's names when a later set waits beside the replica's older rows", async () => {
  vi.spyOn(client, "fetchPersonNames").mockResolvedValue(named(["a", "Alice"], ["b", "Bob"]));
  const { ask, shown } = watchNames(["a"]);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([{ userId: "a", displayName: "Alice", role: "contributor" }], "complete"));
  ask(["a", "b"]);
  await elapse(ZERO_WAIT_DEADLINE_MS);
  await elapse(100);
  expect(shown()).toBe("Alice,Bob|true");

  ask(["a", "b", "c"]);
  expect(shown()).toBe("Alice,Bob|false");
});

/** A REST map cached from before the replica answered never comes back over the replica's newer names. */
it("keeps the replica's newer names when an older cached REST read comes back", async () => {
  vi.spyOn(client, "fetchPersonNames").mockResolvedValueOnce(named(["a", "Alice"])).mockImplementation(/** A later read still in flight. */ () => new Promise(/** Never settles. */ () => undefined));
  const { ask, shown } = watchNames(["a"]);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  await elapse(ZERO_WAIT_DEADLINE_MS);
  await elapse(100);
  act(() => sync.listeners[0]([{ userId: "a", displayName: "Alicia", role: "contributor" }], "complete"));
  act(() => connectTo("disconnected"));
  expect(shown()).toBe("Alicia|true");

  act(() => (sync.options[0].onUpdateNeeded as () => void)());
  ask(["a"]);
  expect(shown()).toBe("Alicia|false");
});

/** Nor does one cached under an id set the page has since left and come back to. */
it("keeps the replica's newer names when the page returns to an id set REST read earlier", async () => {
  vi.spyOn(client, "fetchPersonNames").mockResolvedValueOnce(named(["a", "Alice"])).mockImplementation(/** Every later read still in flight. */ () => new Promise(/** Never settles. */ () => undefined));
  const { ask, shown } = watchNames(["a"]);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  await elapse(ZERO_WAIT_DEADLINE_MS);
  await elapse(100);
  act(() => sync.listeners[0]([{ userId: "a", displayName: "Alicia", role: "contributor" }], "complete"));

  ask(["a", "b"]);
  act(() => (sync.options[0].onUpdateNeeded as () => void)());
  ask(["a"]);
  expect(shown()).toBe("Alicia|false");
});

/** Names REST gave stay shown while the replica is waited on for a grown set. */
it("keeps REST's names while the replica is waited on for a grown id set", async () => {
  vi.spyOn(client, "fetchPersonNames").mockResolvedValue(named(["a", "Alice"]));
  const { ask, shown } = watchNames(["a"]);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  await elapse(ZERO_WAIT_DEADLINE_MS);
  await elapse(100);
  expect(shown()).toBe("Alice|true");

  ask(["a", "b"]);
  expect(shown()).toBe("Alice|false");
});

/** An empty id is no account: neither source is asked for it, and the replica query would refuse it. */
it("drops an empty id before asking either source", async () => {
  stubReplica();
  const rest = vi.spyOn(client, "fetchPersonNames");
  const { rerender } = renderHook(useNamesFor, { wrapper: replicaWrapper, initialProps: { ids: [""] } });
  await waitFor(() => expect(sync.options).toHaveLength(1));
  expect(sync.queries).toHaveLength(0);

  rerender({ ids: ["", "a"] });
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries).toEqual([{ userIds: ["a"] }]);
  expect(rest).not.toHaveBeenCalled();
});

/** A replica that will not answer sends the read to REST, and the fallback is logged once with its reason. */
it("reads names over REST and logs why when the replica will not answer", async () => {
  visitFresh("/runs");
  stubReplica();
  sync.connection = "disconnected";
  const rest = vi.spyOn(client, "fetchPersonNames").mockResolvedValue(named(["a", "Alice"]));
  const { result } = renderHook(/** The names hook, asked for one account. */ () => usePersonNames(["a"]), { wrapper: replicaWrapper });

  await waitFor(() => expect(result.current.data?.get("a")?.name).toBe("Alice"));
  expect(result.current.isSuccess).toBe(true);
  expect(rest).toHaveBeenCalledTimes(1);
  expect(fallbacks()).toEqual(["people.names: not-answering"]);
});
