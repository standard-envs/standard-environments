import { QueryClient, QueryClientProvider, QueryObserver, useQuery, type QueryKey } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { Activity, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiRequestError } from "@/data/client";
import { DatasetRequestError } from "@/data/dataset-client";
import { TrialStreamError } from "@/data/trial-stream";

import { LiveEvents, LiveEventsProvider, readUntil, useBuildingWake, useLiveSubjects } from "./live-events";
import * as liveEvents from "./live-events";
import { emitChange, FakeSource, installFakeEventSource, markReady, streamSubjects } from "./live-events.test-support";

/** Wait one microtask, the tick in which `LiveEvents` reopens its stream. */
const tick = () => new Promise<void>((resolve) => queueMicrotask(resolve));

/** Wait until every finished read has handed over to whatever waits on it. */
const settled = () => new Promise<void>((resolve) => setTimeout(resolve));

/** The options of every live re-read: a running read is never restarted. */
const reread = { cancelRefetch: false };

/** The one call a retry makes: that query alone, refetched if still mounted. */
const retried = (queryKey: QueryKey) => [{ queryKey, exact: true, type: "active" }, reread];

describe("LiveEvents", () => {
  let client: QueryClient;
  let invalidate: ReturnType<typeof vi.spyOn>;
  let refetch: ReturnType<typeof vi.spyOn>;
  let unmount: (() => void)[];
  beforeEach(() => {
    installFakeEventSource();
    client = new QueryClient();
    invalidate = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
    refetch = vi.spyOn(client, "refetchQueries").mockResolvedValue();
    unmount = [];
  });
  afterEach(() => {
    for (const stop of unmount) stop();
    vi.unstubAllGlobals();
  });

  /** Mount a page's observer on a key whose state is already set, so mounting reads nothing. */
  function mounted(queryKey: QueryKey): void {
    // query-core marks a failed query invalidated, so `staleTime` alone would not stop a refetch on mount.
    const observer = new QueryObserver(client, { queryKey, retryOnMount: false, refetchOnMount: false });
    unmount.push(observer.subscribe(() => undefined));
  }

  it("opens one stream per tick for every subscribed subject and re-reads only matches", async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:a", "user:me"], ["job", "a"]);
    live.add(["job:b"], ["job", "b"]);
    await tick();
    expect(FakeSource.instances).toHaveLength(1);
    expect(FakeSource.instances[0].url).toBe("/live?s=job%3Aa&s=job%3Ab&s=user%3Ame");
    FakeSource.instances[0].changed(["job:b"]);
    expect(invalidate).toHaveBeenCalledTimes(1);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["job", "b"] }, reread);
  });

  it("re-reads everything once after a dropped stream comes back, and on resync", async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["job", "a"]);
    live.add(["job:b"], ["job", "b"]);
    await tick();
    const stream = FakeSource.instances[0];
    stream.emit("ready");
    expect(invalidate).toHaveBeenCalledTimes(2);
    await settled();
    stream.onerror?.();
    stream.emit("ready");
    expect(invalidate).toHaveBeenCalledTimes(4);
    await settled();
    stream.emit("ready");
    expect(invalidate).toHaveBeenCalledTimes(4);
    stream.emit("resync");
    expect(invalidate).toHaveBeenCalledTimes(6);
  });

  // Review: the repo sets no per-file line limit; these handover cases share this suite's setup.
  it("rereads verdicts and cards once when an expiring stream hands over", /** Check each subscription recovers once at handover. */ async () => {
    const live = new LiveEvents(client, "/live");
    const verdict = vi.fn();
    const card = vi.fn();
    live.add(["verdict"], verdict);
    live.add(["card"], card);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    verdict.mockClear();
    card.mockClear();
    original.emit("expiring");
    expect(FakeSource.instances).toHaveLength(2);
    const replacement = FakeSource.instances[1];
    expect(original.closed).toBe(false);
    replacement.emit("ready");
    expect(original.closed).toBe(true);
    expect(verdict).toHaveBeenCalledOnce();
    expect(card).toHaveBeenCalledOnce();
    live.close();
  });

  it("recovers a change still queued on the old stream when the replacement is ready", /** Cover a change queued before the replacement subscribed. */ async () => {
    const live = new LiveEvents(client, "/live");
    const read = vi.fn();
    live.add(["job:a"], read);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    read.mockClear();
    original.emit("expiring", "1000");
    const replacement = FakeSource.instances[1];
    /** Deliver the queued change only while the old stream is open. */
    const deliverOldChange = () => { if (!original.closed) original.changed(["job:a"]); };
    replacement.emit("ready");
    deliverOldChange();
    expect(read).toHaveBeenCalledOnce();
    live.close();
  });

  it("recovers at handover when a change crosses the ready switch", /** Cover a change delivered on both sides of the switch. */ async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["job", "a"]);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    await settled();
    invalidate.mockClear();
    original.emit("expiring");
    const replacement = FakeSource.instances[1];
    original.changed(["job:a"]);
    await settled();
    replacement.emit("ready");
    await settled();
    replacement.changed(["job:a"]);
    await settled();
    expect(invalidate).toHaveBeenCalledTimes(3);
    live.close();
  });

  it("only hears the old stream before ready and the replacement afterward", /** Check stream ownership on both sides of ready. */ async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["job", "a"]);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    await settled();
    invalidate.mockClear();
    original.emit("expiring");
    const replacement = FakeSource.instances[1];
    replacement.changed(["job:a"]);
    expect(invalidate).not.toHaveBeenCalled();
    original.changed(["job:a"]);
    expect(invalidate).toHaveBeenCalledTimes(1);
    await settled();
    replacement.emit("ready");
    original.changed(["job:a"]);
    expect(invalidate).toHaveBeenCalledTimes(2);
    await settled();
    replacement.changed(["job:a"]);
    expect(invalidate).toHaveBeenCalledTimes(3);
    live.close();
  });

  it("keeps the old stream after a refused handover, then recovers once on its drop", /** Check refusal preserves the existing recovery path. */ async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["job", "a"]);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    await settled();
    invalidate.mockClear();
    original.emit("expiring", "1000");
    const replacement = FakeSource.instances[1];
    replacement.readyState = FakeSource.CLOSED;
    replacement.onerror?.();
    expect(replacement.closed).toBe(true);
    expect(original.closed).toBe(false);
    expect(invalidate).not.toHaveBeenCalled();
    original.readyState = 0;
    original.onerror?.();
    original.readyState = 1;
    original.emit("ready");
    expect(invalidate).toHaveBeenCalledTimes(1);
    live.close();
  });

  it("does not reopen again for a replacement with the same token expiry", /** Prevent repeated handovers for one token. */ async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["job", "a"]);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    original.emit("expiring", "1000");
    const replacement = FakeSource.instances[1];
    replacement.emit("ready");
    replacement.emit("expiring", "1000");
    expect(FakeSource.instances).toHaveLength(2);
    live.close();
  });

  it("hands over again when the refreshed token reaches its own expiry", /** Check the next token can also hand over. */ async () => {
    const live = new LiveEvents(client, "/live");
    const read = vi.fn();
    live.add(["job:a"], read);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    read.mockClear();
    original.emit("expiring", "1000");
    const replacement = FakeSource.instances[1];
    replacement.emit("ready");
    replacement.emit("expiring", "2000");
    expect(FakeSource.instances).toHaveLength(3);
    const next = FakeSource.instances[2];
    expect(replacement.closed).toBe(false);
    next.emit("ready");
    expect(replacement.closed).toBe(true);
    expect(read).toHaveBeenCalledTimes(2);
    live.close();
  });

  it("hears a subject added during a handover and rereads it once on ready", /** Check newly subscribed subjects survive handover. */ async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["job", "a"]);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    await settled();
    invalidate.mockClear();
    original.emit("expiring", "1000");
    live.add(["job:b"], ["job", "b"]);
    await tick();
    const replacement = FakeSource.instances.at(-1)!;
    expect(replacement.url).toContain("job%3Ab");
    replacement.emit("ready");
    expect(invalidate).toHaveBeenCalledTimes(2);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["job", "b"] }, reread);
    live.close();
  });

  it("retains a subject added during a handover if its replacement is refused", /** Keep a newly added subject after a refusal. */ async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["job", "a"]);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    original.emit("expiring", "1000");
    live.add(["job:b"], ["job", "b"]);
    await tick();
    const failed = FakeSource.instances.at(-1)!;
    failed.readyState = FakeSource.CLOSED;
    failed.onerror?.();
    await tick();
    const replacement = FakeSource.instances.at(-1)!;
    expect(replacement).not.toBe(failed);
    expect(replacement.url).toContain("job%3Ab");
    replacement.emit("ready");
    expect(original.closed).toBe(true);
    live.close();
  });

  it("reopens after both the retiring stream and its replacement close", /** Recover when neither stream remains open. */ async () => {
    vi.useFakeTimers();
    vi.spyOn(Math, "random").mockReturnValue(0);
    try {
      const live = new LiveEvents(client, "/live");
      live.add(["job:a"], ["job", "a"]);
      await vi.advanceTimersByTimeAsync(0);
      const original = FakeSource.instances[0];
      original.emit("ready");
      original.emit("expiring", "1000");
      const replacement = FakeSource.instances[1];
      original.readyState = FakeSource.CLOSED;
      original.onerror?.();
      replacement.readyState = FakeSource.CLOSED;
      replacement.onerror?.();
      await vi.advanceTimersByTimeAsync(2_000);
      expect(FakeSource.instances).toHaveLength(3);
      FakeSource.instances[2].emit("ready");
      live.close();
    } finally {
      vi.useRealTimers();
    }
  });

  /** `heardRevision` rises with each frame and recovery of a subject, whatever the clock says. */
  it("tells each frame and each recovery of a subject apart, even in one millisecond, and not its first ready", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      const live = new LiveEvents(client, "/live");
      live.add(["job:a"], ["job", "a"]);
      await tick();
      const stream = FakeSource.instances[0];
      stream.emit("ready");
      expect(live.heardRevision("job:a")).toBe(0);
      stream.changed(["job:a"]);
      const afterFrame = live.heardRevision("job:a");
      stream.changed(["job:a"]);
      const afterSecondFrame = live.heardRevision("job:a");
      stream.emit("resync");
      const afterResync = live.heardRevision("job:a");
      expect(afterFrame).toBeGreaterThan(0);
      expect(afterSecondFrame).toBeGreaterThan(afterFrame);
      expect(afterResync).toBeGreaterThan(afterSecondFrame);
      stream.onerror?.();
      stream.emit("ready");
      expect(live.heardRevision("job:a")).toBeGreaterThan(afterResync);
    } finally {
      vi.useRealTimers();
    }
  });

  it("re-reads a read that failed on the server's next heartbeat, and never one the API refused", async () => {
    const fails = (error: Error) => () => Promise.reject(error);
    await client.prefetchQuery({ queryKey: ["job", "a"], queryFn: fails(new ApiRequestError("down", 503)), retry: false });
    await client.prefetchQuery({ queryKey: ["job", "b"], queryFn: fails(new ApiRequestError("gone", 404)), retry: false });
    await client.prefetchQuery({ queryKey: ["job", "c"], queryFn: () => Promise.resolve(1) });
    await client.prefetchQuery({ queryKey: ["job", "d"], queryFn: fails(new TypeError("Failed to fetch")), retry: false });
    // A background refetch that fails keeps its data and still reports `status: "error"`.
    await client.prefetchQuery({ queryKey: ["job", "e"], queryFn: () => Promise.resolve(1) });
    await client.fetchQuery({ queryKey: ["job", "e"], queryFn: fails(new ApiRequestError("down", 502)), retry: false }).catch(() => undefined);
    expect(client.getQueryState(["job", "e"])).toMatchObject({ status: "error", data: 1 });
    // A refusal is final whichever client class carries its status.
    await client.prefetchQuery({ queryKey: ["job", "f"], queryFn: fails(new DatasetRequestError("forbidden", 403)), retry: false });
    const live = new LiveEvents(client, "/live");
    for (const id of ["a", "b", "c", "d", "e", "f"]) {
      mounted(["job", id]);
      live.add([`job:${id}`], ["job", id]);
    }
    await tick();
    FakeSource.instances[0].emit("heartbeat");
    expect(refetch.mock.calls, "RED-WITNESS a refusal from any client is final")
      .toEqual(["a", "d", "e"].map((id) => retried(["job", id])));
    expect(invalidate).not.toHaveBeenCalled();
  });

  it("re-reads a timeout, a rate limit and a failure with no status, whichever client threw", async () => {
    const errors = [new ApiRequestError("stalled", 408), new ApiRequestError("slow down", 429),
      new DatasetRequestError("slow down", 429), new TrialStreamError("offline", null, true)];
    const live = new LiveEvents(client, "/live");
    for (const [index, error] of errors.entries()) {
      const queryKey = ["job", String(index)];
      await client.prefetchQuery({ queryKey, queryFn: () => Promise.reject(error), retry: false });
      mounted(queryKey);
      live.add([`job:${index}`], queryKey);
    }
    await tick();
    FakeSource.instances[0].emit("heartbeat");
    expect(refetch.mock.calls, "RED-WITNESS 408 and 429 are asked again")
      .toEqual(errors.map((_, index) => retried(["job", String(index)])));
    expect(invalidate).not.toHaveBeenCalled();
  });

  it("ignores a failed read nobody mounts, which a re-read would not refetch", async () => {
    // A page the viewer left failed under the key prefix a mounted page still reads.
    await client.prefetchQuery({ queryKey: ["board", "old"], queryFn: () => Promise.reject(new ApiRequestError("down", 503)), retry: false });
    await client.prefetchQuery({ queryKey: ["board", "now"], queryFn: () => Promise.resolve(1) });
    mounted(["board", "now"]);
    const live = new LiveEvents(client, "/live");
    live.add(["board:a"], ["board"]);
    await tick();
    FakeSource.instances[0].emit("heartbeat");
    expect(invalidate).not.toHaveBeenCalled();
    expect(refetch).not.toHaveBeenCalled();
  });

  it("retries a read that failed before the tab hid as soon as it is shown, not on a hidden heartbeat", async () => {
    await client.prefetchQuery({ queryKey: ["job", "a"], queryFn: () => Promise.reject(new ApiRequestError("down", 503)), retry: false });
    mounted(["job", "a"]);
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["job", "a"]);
    await tick();
    live.setHidden(true);
    FakeSource.instances[0].emit("heartbeat");
    expect(invalidate).not.toHaveBeenCalled();
    expect(refetch).not.toHaveBeenCalled();
    live.setHidden(false);
    expect(refetch.mock.calls).toEqual([retried(["job", "a"])]);
    expect(invalidate).not.toHaveBeenCalled();
  });

  it("leaves a failed read under a changed key to that key's re-read when the tab is shown", async () => {
    await client.prefetchQuery({ queryKey: ["job", "a"], queryFn: () => Promise.reject(new ApiRequestError("down", 503)), retry: false });
    mounted(["job", "a"]);
    const live = new LiveEvents(client, "/live");
    // A second subscriber of the same key hears nothing while the tab is hidden.
    live.add(["job:a"], ["job", "a"]);
    live.add(["job:b"], ["job", "a"]);
    await tick();
    live.setHidden(true);
    FakeSource.instances[0].changed(["job:a"]);
    live.setHidden(false);
    expect(invalidate.mock.calls).toEqual([[{ queryKey: ["job", "a"] }, reread]]);
    expect(refetch).not.toHaveBeenCalled();
  });

  it.each(["heartbeat", "tab shown"])("asks a failed read alone on a %s, never the refused read beside it", async (wake) => {
    invalidate.mockRestore();
    refetch.mockRestore();
    const refusedRead = vi.fn(() => Promise.reject(new ApiRequestError("forbidden", 403)));
    const failingRead = vi.fn(() => Promise.reject(new ApiRequestError("down", 503)));
    for (const [id, queryFn] of [["refused", refusedRead], ["failing", failingRead]] as const) {
      const observer = new QueryObserver(client, { queryKey: ["job", id], queryFn, retry: false });
      unmount.push(observer.subscribe(() => undefined));
    }
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["job"]);
    await tick();
    await waitFor(() => expect(client.isFetching()).toBe(0));

    if (wake === "heartbeat") FakeSource.instances[0].emit("heartbeat");
    else {
      live.setHidden(true);
      live.setHidden(false);
    }
    await settled();
    await waitFor(() => expect(client.isFetching()).toBe(0));

    expect([refusedRead.mock.calls.length, failingRead.mock.calls.length], "RED-WITNESS only the failed read is asked again")
      .toEqual([1, 2]);
  });

  it("holds a missed change for a subscription added while the tab is hidden until it is shown", async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:x"], ["job", "x"]);
    await tick();
    live.setHidden(true);
    FakeSource.instances[0].changed(["job:a"]);
    const read = vi.fn();
    live.add(["job:a"], read, 0);
    expect(read).not.toHaveBeenCalled();
    live.setHidden(false);
    expect(read).toHaveBeenCalledTimes(1);
  });

  it("forgets a held missed read when its subscriber leaves while the tab is hidden", async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:x"], ["job", "x"]);
    await tick();
    live.setHidden(true);
    FakeSource.instances[0].changed(["job:a"]);
    for (let mount = 0; mount < 3; mount++) live.add(["job:a"], () => undefined, 0)();
    expect((live as unknown as { heldReads: Set<unknown> }).heldReads.size).toBe(0);
  });

  it("re-reads a subject the server first refused once a later stream accepts it", async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["job", "a"]);
    await tick();
    FakeSource.instances[0].emit("ready", JSON.stringify([]));
    invalidate.mockClear();
    live.add(["job:b"], ["job", "b"]);
    await tick();
    FakeSource.instances[1].emit("ready", JSON.stringify(["job:a", "job:b"]));
    expect(invalidate.mock.calls).toEqual([[{ queryKey: ["job", "a"] }, reread], [{ queryKey: ["job", "b"] }, reread]]);
  });

  it("keeps the old stream until the new subject set is ready, then closes every older one", async () => {
    const live = new LiveEvents(client, "/live");
    const removeA = live.add(["job:a"], ["job", "a"]);
    await tick();
    live.add(["job:b"], ["job", "b"]);
    await tick();
    removeA();
    await tick();
    const [first, second, third] = FakeSource.instances;
    expect(first.closed || second.closed).toBe(false);
    second.changed(["job:b"]);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["job", "b"] }, reread);
    third.emit("ready");
    expect(first.closed && second.closed && !third.closed).toBe(true);
    expect(third.url).toBe("/live?s=job%3Ab");
  });

  it("re-reads a subscription once when its stream starts hearing a new subject, and not for one already heard", async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["job", "a"]);
    await tick();
    FakeSource.instances[0].emit("ready");
    expect(invalidate).toHaveBeenCalledTimes(1);
    live.add(["job:a"], ["job", "a", "again"]);
    await tick();
    expect(FakeSource.instances).toHaveLength(1);
    expect(invalidate).toHaveBeenCalledTimes(1);
    live.add(["job:c"], ["job", "c"]);
    await tick();
    FakeSource.instances[1].emit("ready");
    expect(invalidate).toHaveBeenCalledTimes(2);
    expect(invalidate).toHaveBeenLastCalledWith({ queryKey: ["job", "c"] }, reread);
  });

  it("re-reads a subject that left the stream and came back, whichever stream was open meanwhile", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      const live = new LiveEvents(client, "/live");
      live.add(["job:a"], ["job", "a"]);
      let removeB = live.add(["job:b"], ["job", "b"]);
      await tick();
      FakeSource.instances[0].emit("ready");
      await client.fetchQuery({ queryKey: ["job", "b"], queryFn: () => 1 });
      vi.setSystemTime(Date.now() + 1_000);
      // Back before the narrower stream is ready: the old one still carries job:b.
      removeB();
      await tick();
      FakeSource.instances[0].changed(["job:b"]);
      await settled();
      invalidate.mockClear();
      removeB = live.add(["job:b"], ["job", "b"]);
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["job", "b"] }, reread);
      // Back after it: nothing heard job:c meanwhile, so its new stream's ready re-reads it.
      const removeC = live.add(["job:c"], ["job", "c"]);
      await tick();
      FakeSource.instances.at(-1)!.emit("ready");
      await client.fetchQuery({ queryKey: ["job", "c"], queryFn: () => 1 });
      removeC();
      await tick();
      FakeSource.instances.at(-1)!.emit("ready");
      invalidate.mockClear();
      live.add(["job:c"], ["job", "c"]);
      await tick();
      FakeSource.instances.at(-1)!.emit("ready");
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["job", "c"] }, reread);
    } finally {
      vi.useRealTimers();
    }
  });

  it("re-reads a late subscriber whose read began before a change its stream already delivered", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      const live = new LiveEvents(client, "/live");
      live.add(["job:a"], ["job", "a"]);
      await tick();
      FakeSource.instances[0].emit("ready");
      invalidate.mockClear();
      vi.setSystemTime(1_000);
      await client.fetchQuery({ queryKey: ["early"], queryFn: () => 1 });
      vi.setSystemTime(2_000);
      FakeSource.instances[0].changed(["job:a"]);
      vi.setSystemTime(3_000);
      await client.fetchQuery({ queryKey: ["late"], queryFn: () => 1 });
      invalidate.mockClear();
      live.add(["job:a"], ["early"]);
      live.add(["job:a"], ["late"]);
      const read = vi.fn();
      live.add(["job:a"], read, 1_500);
      expect(invalidate).toHaveBeenCalledTimes(1);
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["early"] }, reread);
      expect(read).toHaveBeenCalledOnce();
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not re-read again when the read a frame started changes the subscription's subjects", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      invalidate.mockImplementation(async (filters: { queryKey: readonly unknown[] }) => {
        await client.fetchQuery({ queryKey: filters.queryKey, queryFn: () => 1 });
      });
      vi.setSystemTime(1_000);
      await client.fetchQuery({ queryKey: ["runs"], queryFn: () => 1 });
      const live = new LiveEvents(client, "/live");
      const stop = live.add(["job:a", "user:me"], ["runs"]);
      await tick();
      vi.setSystemTime(2_000);
      FakeSource.instances[0].changed(["job:a", "user:me"]);
      expect(invalidate).toHaveBeenCalledTimes(1);
      stop();
      live.add(["user:me"], ["runs"]);
      expect(invalidate).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("re-reads after EventSource reconnects and resumes change delivery", /** Check reconnect invalidation and subsequent events. */ async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["docs_drafts"], ["docs", "drafts"]);
    await tick();
    const stream = FakeSource.instances[0];
    stream.emit("ready");
    await settled();
    invalidate.mockClear();
    stream.readyState = 0;
    stream.onerror?.();
    stream.readyState = 1;
    stream.emit("ready");
    expect(invalidate).toHaveBeenCalledTimes(1);
    await settled();
    stream.changed(["docs_drafts"]);
    expect(invalidate).toHaveBeenCalledTimes(2);
  });

  it("backs off a refused stream's reopen, and starts over once a stream is ready", async () => {
    vi.useFakeTimers();
    vi.spyOn(Math, "random").mockReturnValue(0);
    try {
      const live = new LiveEvents(client, "/live");
      live.add(["job:a"], ["job", "a"]);
      await vi.advanceTimersByTimeAsync(0);
      const refuse = () => {
        const stream = FakeSource.instances.at(-1)!;
        stream.readyState = FakeSource.CLOSED;
        stream.onerror?.();
      };
      for (const delay of [2_000, 4_000, 8_000]) {
        const opened = FakeSource.instances.length;
        refuse();
        await vi.advanceTimersByTimeAsync(delay - 1);
        expect(FakeSource.instances).toHaveLength(opened);
        await vi.advanceTimersByTimeAsync(1);
        expect(FakeSource.instances).toHaveLength(opened + 1);
      }
      FakeSource.instances.at(-1)!.emit("ready");
      const opened = FakeSource.instances.length;
      refuse();
      await vi.advanceTimersByTimeAsync(2_000);
      expect(FakeSource.instances).toHaveLength(opened + 1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("closes the stream when the last subscription leaves", async () => {
    const live = new LiveEvents(client, "/live");
    const remove = live.add(["job:a"], ["job", "a"]);
    await tick();
    remove();
    await tick();
    expect(FakeSource.instances[0].closed).toBe(true);
    expect(FakeSource.instances).toHaveLength(1);
  });
});

describe("LiveEvents reads", () => {
  type Read = { readonly signal: AbortSignal; readonly finish: () => void; readonly fail: () => void };
  let client: QueryClient;
  let stops: (() => void)[];
  beforeEach(() => {
    installFakeEventSource();
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    stops = [];
  });
  afterEach(() => {
    for (const stop of stops) stop();
    vi.unstubAllGlobals();
  });

  /** Mount a query whose reads stay open until the test finishes them, and record each one. */
  function heldQuery(queryKey: QueryKey): Read[] {
    const reads: Read[] = [];
    const observer = new QueryObserver(client, {
      queryKey,
      queryFn: ({ signal }) => new Promise<number>((resolve, reject) => reads.push({
        signal, finish: () => resolve(reads.length), fail: () => reject(new ApiRequestError("down", 503)),
      })),
    });
    stops.push(observer.subscribe(() => undefined));
    return reads;
  }

  /** Mount a held query, land its first read, and open a stream listening on `job:a`. */
  async function listening(): Promise<Read[]> {
    const reads = heldQuery(["runs"]);
    reads[0].finish();
    await settled();
    new LiveEvents(client, "/live").add(["job:a"], ["runs"]);
    await tick();
    return reads;
  }

  it("leaves a failed read's running retry alone when a heartbeat lands during it", async () => {
    const reads = await listening();
    FakeSource.instances[0].changed(["job:a"]);
    await settled();
    reads[1].fail();
    await settled();
    FakeSource.instances[0].emit("heartbeat");
    await settled();
    expect(reads).toHaveLength(3);
    FakeSource.instances[0].emit("heartbeat");
    await settled();
    reads[2].finish();
    await settled();
    expect(reads).toHaveLength(3);
  });

  it("starts one read for a frame with no read running", async () => {
    const reads = await listening();
    FakeSource.instances[0].changed(["job:a"]);
    await settled();
    expect(reads).toHaveLength(2);
  });

  it("holds three frames during a read, aborts nothing, and reads exactly once after it", async () => {
    const reads = await listening();
    FakeSource.instances[0].changed(["job:a"]);
    await settled();
    for (let frame = 0; frame < 3; frame += 1) FakeSource.instances[0].changed(["job:a"]);
    await settled();
    expect(reads[1].signal.aborted).toBe(false);
    expect(reads).toHaveLength(2);
    reads[1].finish();
    await settled();
    expect(reads).toHaveLength(3);
    reads[2].finish();
    await settled();
    expect(reads).toHaveLength(3);
  });

  it("reads once more for a frame during the follow-up read, and then stops", async () => {
    const reads = await listening();
    FakeSource.instances[0].changed(["job:a"]);
    await settled();
    FakeSource.instances[0].changed(["job:a"]);
    reads[1].finish();
    await settled();
    FakeSource.instances[0].changed(["job:a"]);
    reads[2].finish();
    await settled();
    expect(reads).toHaveLength(4);
    reads[3].finish();
    await settled();
    expect(reads).toHaveLength(4);
  });

  it("holds a key's gate only while a re-read runs or waits, so visited keys are not kept", async () => {
    const reads = heldQuery(["runs"]);
    reads[0].finish();
    await settled();
    const live = new LiveEvents(client, "/live");
    stops.push(live.add(["job:a"], ["runs"]));
    await tick();
    const gates = (live as unknown as { gates: Map<string, unknown> }).gates;
    FakeSource.instances[0].changed(["job:a"]);
    await settled();
    FakeSource.instances[0].changed(["job:a"]);
    reads[1].finish();
    await settled();
    expect(gates.size).toBe(1);
    reads[2].finish();
    await settled();
    expect(reads).toHaveLength(3);
    expect(gates.size).toBe(0);
  });

  it("reads after a read the stream did not start, because it began before the change", async () => {
    const reads = await listening();
    void client.refetchQueries({ queryKey: ["runs"] });
    await settled();
    FakeSource.instances[0].changed(["job:a"]);
    await settled();
    expect(reads[1].signal.aborted).toBe(false);
    expect(reads).toHaveLength(2);
    reads[1].finish();
    await settled();
    expect(reads).toHaveLength(3);
  });

  it("folds every frame heard while waiting on a read it did not start into one read after it", async () => {
    const reads = await listening();
    void client.refetchQueries({ queryKey: ["runs"] });
    await settled();
    FakeSource.instances[0].changed(["job:a"]);
    FakeSource.instances[0].changed(["job:a"]);
    await settled();
    FakeSource.instances[0].changed(["job:a"]);
    reads[1].finish();
    await settled();
    expect(reads).toHaveLength(3);
    reads[2].finish();
    await settled();
    expect(reads).toHaveLength(3);
  });

  it("still reads once more for a frame during the read that follows the wait", async () => {
    const reads = await listening();
    void client.refetchQueries({ queryKey: ["runs"] });
    await settled();
    FakeSource.instances[0].changed(["job:a"]);
    reads[1].finish();
    await settled();
    FakeSource.instances[0].changed(["job:a"]);
    reads[2].finish();
    await settled();
    expect(reads).toHaveLength(4);
  });

  it("reads a key once when two subscribers hear one frame", async () => {
    const reads = heldQuery(["runs"]);
    reads[0].finish();
    await settled();
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["runs"]);
    live.add(["job:a", "job:b"], ["runs"]);
    await tick();
    FakeSource.instances[0].changed(["job:a"]);
    await settled();
    expect(reads).toHaveLength(2);
    reads[1].finish();
    await settled();
    expect(reads).toHaveLength(2);
  });
});

it("is not exported once the card relist is gone", () => {
  expect("waitForQuery" in liveEvents).toBe(false);
});

describe("readUntil", () => {
  beforeEach(() => installFakeEventSource());
  afterEach(() => vi.unstubAllGlobals());

  it("reads again only on a change or once the stream listens, and resolves when done", async () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      const live = new LiveEvents(client, "/live");
      const read = vi.fn().mockResolvedValueOnce("listing").mockResolvedValueOnce("listing").mockResolvedValue("listed");
      const result = readUntil(live, { subjects: ["listings:me"], read, done: (value) => value === "listed",
        deadlineMs: 120_000, timeout: () => new Error("late"), cancelled: () => false, since: Date.now() });
      await vi.advanceTimersByTimeAsync(60_000);
      expect(read).not.toHaveBeenCalled();
      FakeSource.instances[0].emit("ready");
      await vi.advanceTimersByTimeAsync(1);
      expect(read).toHaveBeenCalledTimes(1);
      FakeSource.instances[0].changed(["listings:me"]);
      await vi.advanceTimersByTimeAsync(1);
      FakeSource.instances[0].changed(["listings:me"]);
      await expect(result).resolves.toBe("listed");
      expect(read).toHaveBeenCalledTimes(3);
      await vi.advanceTimersByTimeAsync(1);
      expect(FakeSource.instances[0].closed).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it("holds a change that lands mid-read and reads once more after, never two at a time", async () => {
    vi.useFakeTimers();
    try {
      const live = new LiveEvents(new QueryClient(), "/live");
      const pending: ((value: string) => void)[] = [];
      const read = vi.fn(() => new Promise<string>((resolve) => pending.push(resolve)));
      const result = readUntil(live, { subjects: ["endpoints:me"], read, done: (value) => value === "loaded",
        deadlineMs: null, timeout: () => new Error("late"), cancelled: () => false, since: Date.now() });
      await vi.advanceTimersByTimeAsync(0);
      FakeSource.instances[0].changed(["endpoints:me"]);
      FakeSource.instances[0].changed(["endpoints:me"]);
      FakeSource.instances[0].changed(["endpoints:me"]);
      expect(read).toHaveBeenCalledTimes(1);
      pending[0]("loading");
      await vi.advanceTimersByTimeAsync(0);
      expect(read).toHaveBeenCalledTimes(2);
      pending[1]("loaded");
      await expect(result).resolves.toBe("loaded");
      expect(read).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("hands its caller one more read on demand, through the same gate, and reads on no clock of its own", async () => {
    vi.useFakeTimers();
    try {
      const live = new LiveEvents(new QueryClient(), "/live");
      const read = vi.fn().mockResolvedValueOnce("loading").mockResolvedValueOnce("loaded");
      let reread: () => void = () => undefined;
      const result = readUntil(live, { subjects: ["endpoints:me"], read, done: (value) => value === "loaded",
        deadlineMs: null, timeout: () => new Error("late"), cancelled: () => false, since: Date.now(),
        onReread: (run) => { reread = run; } });
      await vi.advanceTimersByTimeAsync(60_000);
      expect(read).not.toHaveBeenCalled();
      reread();
      await vi.advanceTimersByTimeAsync(0);
      expect(read).toHaveBeenCalledTimes(1);
      reread();
      await expect(result).resolves.toBe("loaded");
      expect(read).toHaveBeenCalledTimes(2);
      reread();
      await vi.advanceTimersByTimeAsync(0);
      expect(read).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("rejects at the deadline without reading", async () => {
    vi.useFakeTimers();
    try {
      const live = new LiveEvents(new QueryClient(), "/live");
      const read = vi.fn();
      const result = readUntil(live, { subjects: ["listings:me"], read, done: () => false,
        deadlineMs: 120_000, timeout: () => new Error("late"), cancelled: () => false, since: Date.now() });
      const settled = expect(result).rejects.toThrow("late");
      await vi.advanceTimersByTimeAsync(120_000);
      await settled;
      expect(read).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("LiveEventsProvider", () => {
  beforeEach(() => installFakeEventSource());
  afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

  it("keeps its stream while the tab is hidden, so showing the tab re-reads nothing", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const read = vi.fn(async () => ["job:a"]);
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}><LiveEventsProvider>{children}</LiveEventsProvider></QueryClientProvider>
    );
    renderHook(() => {
      const runs = useQuery({ queryKey: ["runs"], queryFn: read });
      useLiveSubjects(["user:me", ...(runs.data ?? [])], ["runs"]);
    }, { wrapper });
    await waitFor(() => expect(streamSubjects()).toEqual(["job:a", "user:me"]));
    markReady();
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    const opened = FakeSource.instances.length;
    for (const state of ["hidden", "visible"] as const) {
      vi.spyOn(document, "visibilityState", "get").mockReturnValue(state);
      document.dispatchEvent(new Event("visibilitychange"));
    }
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(FakeSource.instances).toHaveLength(opened);
    expect(FakeSource.instances.at(-1)?.closed).toBe(false);
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("holds changes that arrive while the tab is hidden and re-reads them once when it is shown", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const read = vi.fn(async () => ["job:a"]);
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}><LiveEventsProvider>{children}</LiveEventsProvider></QueryClientProvider>
    );
    renderHook(() => {
      const runs = useQuery({ queryKey: ["runs"], queryFn: read });
      useLiveSubjects(["user:me", ...(runs.data ?? [])], ["runs"]);
    }, { wrapper });
    await waitFor(() => expect(streamSubjects()).toEqual(["job:a", "user:me"]));
    markReady();
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    const show = (state: "hidden" | "visible") => {
      vi.spyOn(document, "visibilityState", "get").mockReturnValue(state);
      document.dispatchEvent(new Event("visibilitychange"));
    };
    show("hidden");
    for (let change = 0; change < 5; change++) emitChange(["job:a"]);
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(read).toHaveBeenCalledTimes(2);
    show("visible");
    await waitFor(() => expect(read).toHaveBeenCalledTimes(3));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(read).toHaveBeenCalledTimes(3);
  });

  it("re-reads once on ready and once per change after the provider is hidden and shown", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(1_000);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let finished = false;
    const read = vi.fn(async () => (finished ? [] : ["job:a"]));
    let mode: "visible" | "hidden" = "visible";
    /** Mount the query client, an `<Activity>` the test hides and shows, and the stream. */
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}><Activity mode={mode}><LiveEventsProvider>{children}</LiveEventsProvider></Activity></QueryClientProvider>
    );
    const view = renderHook(() => {
      const runs = useQuery({ queryKey: ["runs"], queryFn: read });
      useLiveSubjects(["user:me", ...(runs.data ?? [])], ["runs"]);
    }, { wrapper });
    await waitFor(() => expect(streamSubjects()).toEqual(["job:a", "user:me"]));
    markReady();
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    mode = "hidden";
    view.rerender();
    mode = "visible";
    view.rerender();
    await waitFor(() => expect(streamSubjects()).toEqual(["job:a", "user:me"]));
    const shown = read.mock.calls.length;
    markReady();
    await waitFor(() => expect(read).toHaveBeenCalledTimes(shown + 1));
    vi.setSystemTime(2_000);
    finished = true;
    emitChange(["job:a", "user:me"]);
    await waitFor(() => expect(streamSubjects()).toEqual(["user:me"]));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(read).toHaveBeenCalledTimes(shown + 2);
  });
});

describe("useBuildingWake", () => {
  beforeEach(() => installFakeEventSource());
  afterEach(() => { vi.unstubAllGlobals(); });

  it("re-reads a Building page when its owner's page is stored, and listens no longer once it is not", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    // Building until the third read: the first, the stream's ready re-read, then the wake.
    const read = vi.fn(async () => ({ building: read.mock.calls.length < 3 }));
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}><LiveEventsProvider>{children}</LiveEventsProvider></QueryClientProvider>
    );
    renderHook(() => {
      const page = useQuery({ queryKey: ["board"], queryFn: read });
      useBuildingWake(page.data, "b1", ["board"]);
    }, { wrapper });
    await waitFor(() => expect(streamSubjects()).toEqual(["leaderboard:b1"]));
    markReady();
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    emitChange(["leaderboard:b1"]);
    await waitFor(() => expect(read).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(streamSubjects()).toEqual([]));
  });
});
