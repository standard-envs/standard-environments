import { act, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { useInvalidateZeroReadClient, useZeroListChange, useZeroReadClient, ZeroReadProvider } from "./zero-reads";
import { resetSync, sync, syncJwt } from "./zero-reads.test-support";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => (await import("./zero-reads.test-support")).queriesModule);
vi.mock("@rocicorp/zero", async () => (await import("./zero-reads.test-support")).zeroModule);

afterEach(() => { vi.useRealTimers(); resetSync(); });

/** A mint reply: a token and the generation of the permission list it was minted under. */
const minted = (token: string, generation: number) => Response.json({ token: syncJwt(token), expires_at: 9999999999, permissions_generation: generation });
/** Deliver the viewer's own row, at list generation *generation*, to the provider's *watch*th watch. */
const showGeneration = (generation: number, watch = 0) => act(() => { sync.listeners[watch]({ userId: "alice", displayScrubGeneration: 0, permissionsGeneration: generation }, "complete"); });
/** Mount the provider over a mint that answers each call with the next of *replies*, and wait for its replica. */
async function mounted(...replies: (() => Response | Promise<Response>)[]) {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  let call = 0;
  const fetch = vi.fn(async () => replies[Math.min(call++, replies.length - 1)]());
  vi.stubGlobal("fetch", fetch);
  const view = render(<ZeroReadProvider><span /></ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  return { fetch, view };
}

it("watches the viewer's own row and mints a fresh token once it shows a list newer than the token's", async () => {
  const { fetch, view } = await mounted(() => minted("first", 4), () => minted("second", 5));
  expect(sync.queries).toEqual([{ viewer: {} }]);
  showGeneration(4);
  expect(fetch).toHaveBeenCalledTimes(1);
  showGeneration(5);
  await waitFor(() => expect(sync.connect).toHaveBeenCalledWith({ auth: syncJwt("second") }));
  expect(fetch).toHaveBeenCalledTimes(2);
  // The row at the new token's generation asks for nothing more.
  showGeneration(5);
  expect(fetch).toHaveBeenCalledTimes(2);
  view.unmount();
  expect(sync.destroy).toHaveBeenCalledTimes(1);
});

/** Show the generation the provider says the viewer's list moved to. */
function ListChange() {
  return <span data-testid="list">{useZeroListChange() ?? "as minted"}</span>;
}

it("tells its readers when the viewer's list moved past the token's, and not while the row still shows the token's list", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const replies = [minted("first", 4), minted("second", 5)];
  vi.stubGlobal("fetch", vi.fn(async () => replies.shift()));
  const view = render(<ZeroReadProvider><ListChange /></ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  showGeneration(4);
  expect(view.getByTestId("list")).toHaveTextContent("as minted");
  showGeneration(5);
  expect(view.getByTestId("list")).toHaveTextContent("5");
});

it("names each move by its generation, so two moves in one millisecond are two changes", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => minted("first", 4)));
  const view = render(<ZeroReadProvider><ListChange /></ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  const clock = vi.spyOn(Date, "now").mockReturnValue(1_800_000_000_000);
  showGeneration(5);
  const first = view.getByTestId("list").textContent;
  showGeneration(6);
  clock.mockRestore();
  expect(view.getByTestId("list").textContent).not.toBe(first);
});

it("tells its readers when a refreshed token is the first to name a newer list", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const replies = [minted("first", 4), minted("refreshed", 5)];
  vi.stubGlobal("fetch", vi.fn(async () => replies.shift()));
  const view = render(<ZeroReadProvider><ListChange /></ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  await act(async () => { await vi.advanceTimersByTimeAsync(4 * 60_000); });
  await waitFor(() => expect(sync.connect).toHaveBeenCalledWith({ auth: syncJwt("refreshed") }));
  // The row then arrives at the token's own generation, so the watch alone would say nothing.
  showGeneration(5);
  expect(view.getByTestId("list")).toHaveTextContent("5");
});

/** The list change, beside a button that refuses the mounted replica as a REST read answering 403 does. */
function ListChangeAndRefusal() {
  const client = useZeroReadClient();
  const refuse = useInvalidateZeroReadClient();
  return <><ListChange /><button disabled={!client} onClick={() => client && refuse(client)}>refuse</button></>;
}

it("tells its readers when the token minted after a refused replica is the first to name a newer list", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const replies = [minted("first", 4), minted("restarted", 5)];
  vi.stubGlobal("fetch", vi.fn(async () => replies.shift()));
  const view = render(<ZeroReadProvider><ListChangeAndRefusal /></ZeroReadProvider>);
  await waitFor(() => expect(view.getByText("refuse")).toBeEnabled());
  fireEvent.click(view.getByText("refuse"));
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
  await waitFor(() => expect(sync.options).toHaveLength(2));
  expect(view.getByTestId("list")).toHaveTextContent("5");
});

it("mints again when the row's first answer is already past the token's generation", async () => {
  const { fetch } = await mounted(() => minted("first", 4), () => minted("second", 5));
  showGeneration(5);
  await waitFor(() => expect(sync.connect).toHaveBeenCalledWith({ auth: syncJwt("second") }));
  expect(fetch).toHaveBeenCalledTimes(2);
});

it("lets a newer change take over a mint still in flight, and keeps one four-minute refresh", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  let release: (() => void) | undefined;
  const { fetch } = await mounted(() => minted("first", 4),
    async () => { await new Promise<void>((resolve) => { release = resolve; }); return minted("overtaken", 5); },
    () => minted("third", 6), () => minted("refreshed", 6));
  showGeneration(5);
  await waitFor(() => expect(release).toBeTypeOf("function"));
  showGeneration(6);
  await waitFor(() => expect(sync.connect).toHaveBeenCalledWith({ auth: syncJwt("third") }));
  await act(async () => { release!(); await vi.advanceTimersByTimeAsync(1_000); });
  expect(sync.connect).not.toHaveBeenCalledWith({ auth: syncJwt("overtaken") });
  expect(fetch).toHaveBeenCalledTimes(3);
  // One refresh timer survives the two mints: four minutes on, one more mint and no second.
  await act(async () => { await vi.advanceTimersByTimeAsync(4 * 60_000); });
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(4));
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(fetch).toHaveBeenCalledTimes(4);
});

it("drops the watch with a skewed client and starts one on the client that replaces it", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const { fetch } = await mounted(() => minted("first", 4), () => minted("retried", 4), () => minted("third", 5));
  act(() => { (sync.options[0].onUpdateNeeded as (reason: { type: string; message: string }) => void)({ type: "SchemaVersionNotSupported", message: "schema skew" }); });
  expect(sync.destroy).toHaveBeenCalledTimes(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
  await waitFor(() => expect(sync.options).toHaveLength(2));
  await waitFor(() => expect(sync.queries).toEqual([{ viewer: {} }, { viewer: {} }]));
  // The dropped client's watch asks for nothing; the replacement's mints again.
  showGeneration(5);
  expect(fetch).toHaveBeenCalledTimes(2);
  showGeneration(5, 1);
  await waitFor(() => expect(sync.connect).toHaveBeenCalledWith({ auth: syncJwt("third") }));
});

it("starts no watch under a token whose reply names no generation, and starts it once a refreshed token names one", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const { fetch } = await mounted(() => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 }), () => minted("refreshed", 4));
  expect(sync.queries).toEqual([]);
  await act(async () => { await vi.advanceTimersByTimeAsync(4 * 60_000); });
  await waitFor(() => expect(sync.queries).toEqual([{ viewer: {} }]));
  showGeneration(5);
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(3));
});
