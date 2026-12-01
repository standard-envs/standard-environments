import { QueryClient } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";

import { LiveEvents } from "./live-events";
import { FakeSource, installFakeEventSource } from "./live-events.test-support";

/** Wait until the live client opens its next stream. */
const tick = () => new Promise<void>(/** Resolve after the queued open. */ (resolve) => queueMicrotask(resolve));

afterEach(/** Restore the browser's EventSource. */ () => { vi.unstubAllGlobals(); });

it("drains an unchanged stream without rereading its subscriptions", /** Wait for the old stream's end before switching. */ async () => {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  const read = vi.fn();
  live.add(["job:a"], read);
  await tick();
  const original = FakeSource.instances[0];
  original.emit("stream", "old-stream");
  original.emit("ready");
  read.mockClear();
  original.emit("expiring", "1000");
  const replacement = FakeSource.instances[1];
  replacement.emit("ready");
  expect(original.closed).toBe(false);
  expect(read).not.toHaveBeenCalled();
  original.emit("end");
  expect(original.closed).toBe(true);
  expect(read).not.toHaveBeenCalled();
  live.close();
});

it("buffers replacement changes and delivers the old queue before switching", /** Deliver each side of the barrier. */ async () => {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  const read = vi.fn();
  live.add(["job:a"], read);
  await tick();
  const old = FakeSource.instances[0];
  old.emit("stream", "old-stream");
  old.emit("ready");
  read.mockClear();
  old.emit("expiring", "1000");
  const next = FakeSource.instances[1];
  expect(next.url).toContain("retire=old-stream");
  next.changed(["job:a"]);
  next.emit("ready");
  expect(read).not.toHaveBeenCalled();
  old.changed(["job:a"]);
  expect(read).toHaveBeenCalledTimes(1);
  old.emit("end");
  expect(read).toHaveBeenCalledTimes(2);
  next.changed(["job:a"]);
  expect(read).toHaveBeenCalledTimes(3);
  live.close();
});

it("accepts end before ready without treating the old EOF as a gap", /** End can precede the replacement's initial authorization. */ async () => {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  const read = vi.fn();
  live.add(["job:a"], read);
  await tick();
  const old = FakeSource.instances[0];
  old.emit("stream", "old-stream");
  old.emit("ready");
  read.mockClear();
  old.emit("expiring", "1000");
  const next = FakeSource.instances[1];
  old.emit("end");
  old.onerror?.();
  next.emit("ready");
  expect(read).not.toHaveBeenCalled();
  live.close();
});

it("recovers once when the old stream drops after the replacement is ready", /** The existing disconnect supplies the fallback. */ async () => {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  const read = vi.fn();
  live.add(["job:a"], read);
  await tick();
  const old = FakeSource.instances[0];
  old.emit("stream", "old-stream");
  old.emit("ready");
  read.mockClear();
  old.emit("expiring", "1000");
  const next = FakeSource.instances[1];
  next.changed(["job:a"]);
  next.emit("ready");
  old.onerror?.();
  expect(read).toHaveBeenCalledTimes(1);
  old.onerror?.();
  next.emit("ready");
  expect(read).toHaveBeenCalledTimes(1);
  live.close();
});

it("recovers after a signaled replacement drops and reconnects", /** Do not restore a stream already asked to retire. */ async () => {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  const read = vi.fn();
  live.add(["job:a"], read);
  await tick();
  const old = FakeSource.instances[0];
  old.emit("stream", "old-stream");
  old.emit("ready");
  read.mockClear();
  old.emit("expiring", "1000");
  const next = FakeSource.instances[1];
  next.onerror?.();
  old.emit("end");
  next.emit("ready");
  expect(read).toHaveBeenCalledTimes(1);
  live.close();
});

it("waits for the stream capability when expiry is announced first", /** The bridge can announce at the first frame boundary. */ async () => {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  const read = vi.fn();
  live.add(["job:a"], read);
  await tick();
  const old = FakeSource.instances[0];
  old.emit("ready");
  read.mockClear();
  old.emit("expiring", "1000");
  expect(FakeSource.instances).toHaveLength(1);
  old.emit("stream", "old-stream");
  expect(FakeSource.instances).toHaveLength(2);
  const next = FakeSource.instances[1];
  expect(next.url).toContain("retire=old-stream");
  next.emit("ready");
  old.emit("end");
  expect(read).not.toHaveBeenCalled();
  live.close();
});

it("does not retire a stale capability after EventSource reconnects", /** Each server response owns a different stream. */ async () => {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  live.add(["job:a"], vi.fn<() => void>());
  await tick();
  const source = FakeSource.instances[0];
  source.emit("stream", "first-stream");
  source.emit("ready");
  source.onerror?.();
  source.emit("expiring", "1000");
  expect(FakeSource.instances).toHaveLength(1);
  source.emit("stream", "second-stream");
  expect(FakeSource.instances[1].url).toContain("retire=second-stream");
  live.close();
});

it("recovers once if the old stream drops before replacement ready", /** The replacement's ready event performs the single recovery. */ async () => {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  const read = vi.fn();
  live.add(["job:a"], read);
  await tick();
  const old = FakeSource.instances[0];
  old.emit("stream", "old-stream");
  old.emit("ready");
  read.mockClear();
  old.emit("expiring", "1000");
  const next = FakeSource.instances[1];
  next.changed(["job:a"]);
  old.onerror?.();
  expect(read).not.toHaveBeenCalled();
  next.emit("ready");
  next.emit("ready");
  expect(read).toHaveBeenCalledTimes(1);
  live.close();
});

it("holds a replacement resync until both sides finish handover", /** A listener gap requires one recovery even when old drains. */ async () => {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  const read = vi.fn();
  live.add(["job:a"], read);
  await tick();
  const old = FakeSource.instances[0];
  old.emit("stream", "old-stream");
  old.emit("ready");
  read.mockClear();
  old.emit("expiring", "1000");
  const next = FakeSource.instances[1];
  next.emit("resync");
  old.emit("end");
  expect(read).not.toHaveBeenCalled();
  next.emit("ready");
  expect(read).toHaveBeenCalledTimes(1);
  live.close();
});
