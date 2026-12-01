import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LiveEvents } from "./live-events";
import { FakeSource, installFakeEventSource } from "./live-events.test-support";

/** Wait for the scheduled stream open. */
const tick = () => new Promise<void>(/** Resolve in the next microtask. */ (resolve) => queueMicrotask(resolve));

/** Wait for one-at-a-time reads to settle. */
const settled = () => new Promise<void>(/** Resolve after the queued reads. */ (resolve) => setTimeout(resolve));

/** The invalidation keeps any already running read. */
const reread = { cancelRefetch: false };

describe("live stream handover", () => {
  let client: QueryClient;
  let invalidate: ReturnType<typeof vi.spyOn>;
  beforeEach(/** Create an isolated client and event source. */ () => {
    installFakeEventSource();
    client = new QueryClient();
    invalidate = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
  });
  afterEach(/** Restore the event source. */ () => { vi.unstubAllGlobals(); });

  it("leaves verdicts and cards alone when an unchanged stream drains", /** Quiet handover needs no recovery read. */ async () => {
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
    original.emit("stream", "old-stream");
    original.emit("expiring");
    expect(FakeSource.instances).toHaveLength(2);
    const replacement = FakeSource.instances[1];
    expect(original.closed).toBe(false);
    replacement.emit("ready");
    expect(original.closed).toBe(false);
    original.emit("end");
    expect(original.closed).toBe(true);
    expect(verdict).not.toHaveBeenCalled();
    expect(card).not.toHaveBeenCalled();
    live.close();
  });

  it("reads a committed change that only the retiring stream could have heard", /** The recovery covers a change queued before the replacement subscribed. */ async () => {
    const live = new LiveEvents(client, "/live");
    let stored = 0;
    let observed = -1;
    const read = vi.fn(/** Read the current stored value. */ () => { observed = stored; });
    live.add(["job:a"], read);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    read.mockClear();
    stored = 1;
    original.emit("stream", "old-stream");
    original.emit("expiring", "1000");
    const replacement = FakeSource.instances[1];
    replacement.emit("ready");
    expect(original.closed).toBe(false);
    original.changed(["job:a"]);
    original.emit("end");
    expect(original.closed).toBe(true);
    expect(read).toHaveBeenCalledOnce();
    expect(observed).toBe(1);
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
    original.emit("stream", "old-stream");
    original.emit("expiring");
    const replacement = FakeSource.instances[1];
    original.changed(["job:a"]);
    await settled();
    replacement.emit("ready");
    await settled();
    replacement.changed(["job:a"]);
    original.emit("end");
    await settled();
    expect(invalidate).toHaveBeenCalledTimes(2);
    live.close();
  });

  it("buffers the replacement until the old stream ends", /** Check stream ownership on both sides of ready. */ async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["job", "a"]);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    await settled();
    invalidate.mockClear();
    original.emit("stream", "old-stream");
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
    original.emit("end");
    expect(invalidate).toHaveBeenCalledTimes(3);
    await settled();
    replacement.changed(["job:a"]);
    expect(invalidate).toHaveBeenCalledTimes(4);
    live.close();
  });

  it("recovers once after a refused replacement and old stream drop", /** Wait for the replacement retry before recovering. */ async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["job", "a"]);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    await settled();
    invalidate.mockClear();
    original.emit("stream", "old-stream");
    original.emit("expiring", "1000");
    const replacement = FakeSource.instances[1];
    vi.useFakeTimers();
    try {
      replacement.readyState = FakeSource.CLOSED;
      replacement.onerror?.();
      expect(replacement.closed).toBe(true);
      expect(original.closed).toBe(false);
      expect(invalidate).not.toHaveBeenCalled();
      original.readyState = 0;
      original.onerror?.();
      await vi.advanceTimersByTimeAsync(2_500);
      FakeSource.instances.at(-1)!.emit("ready");
      expect(invalidate).toHaveBeenCalledTimes(1);
      live.close();
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not reopen again for a replacement with the same token expiry", /** Prevent repeated handovers for one token. */ async () => {
    const live = new LiveEvents(client, "/live");
    live.add(["job:a"], ["job", "a"]);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    original.emit("stream", "old-stream");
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
    original.emit("stream", "old-stream");
    original.emit("expiring", "1000");
    const replacement = FakeSource.instances[1];
    replacement.emit("ready");
    original.emit("end");
    replacement.emit("stream", "replacement-stream");
    replacement.emit("expiring", "2000");
    expect(FakeSource.instances).toHaveLength(3);
    const next = FakeSource.instances[2];
    expect(replacement.closed).toBe(false);
    next.emit("ready");
    expect(replacement.closed).toBe(false);
    replacement.emit("end");
    expect(replacement.closed).toBe(true);
    expect(read).not.toHaveBeenCalled();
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
    original.emit("stream", "old-stream");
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
    original.emit("stream", "old-stream");
    original.emit("expiring", "1000");
    live.add(["job:b"], ["job", "b"]);
    await tick();
    const failed = FakeSource.instances.at(-1)!;
    vi.useFakeTimers();
    failed.readyState = FakeSource.CLOSED;
    failed.onerror?.();
    await vi.advanceTimersByTimeAsync(2_500);
    vi.useRealTimers();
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
      original.emit("stream", "old-stream");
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

  it("does not open a replacement while hidden and recovers when shown", /** Hidden tabs wait for expiry rather than refreshing. */ async () => {
    const live = new LiveEvents(client, "/live");
    const read = vi.fn();
    live.add(["job:a"], read);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    read.mockClear();
    live.setHidden(true);
    original.emit("stream", "old-stream");
    original.emit("expiring", "1000");
    expect(FakeSource.instances).toHaveLength(1);
    original.onerror?.();
    original.emit("ready");
    expect(read).not.toHaveBeenCalled();
    live.setHidden(false);
    expect(read).toHaveBeenCalledOnce();
    live.close();
  });

  it("recovers once if the old stream expires before the replacement is ready", /** A slow replacement still recovers after the existing disconnect. */ async () => {
    const live = new LiveEvents(client, "/live");
    const read = vi.fn();
    live.add(["job:a"], read);
    await tick();
    const original = FakeSource.instances[0];
    original.emit("ready");
    read.mockClear();
    original.emit("stream", "old-stream");
    original.emit("expiring", "1000");
    const replacement = FakeSource.instances[1];
    original.onerror?.();
    expect(read).not.toHaveBeenCalled();
    replacement.emit("ready");
    replacement.emit("ready");
    expect(read).toHaveBeenCalledOnce();
    expect(original.closed).toBe(true);
    live.close();
  });
});
