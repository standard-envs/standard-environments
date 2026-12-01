import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { waitFor } from "@testing-library/react";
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

it.each(["ready-first", "end-first"])("recovers with %s when expiry starts while an older stream is retiring", /** An older queued change needs one recovery read. */ async (order) => {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  const readA = vi.fn();
  const readB = vi.fn();
  live.add(["job:a"], readA);
  await tick();
  const first = FakeSource.instances[0];
  first.emit("ready");
  readA.mockClear();
  live.add(["job:b"], readB);
  await tick();
  const second = FakeSource.instances[1];
  second.emit("stream", "second-stream");
  second.emit("expiring", "1000");
  const third = FakeSource.instances[2];
  first.changed(["job:a"]);
  if (order === "ready-first") {
    third.emit("ready");
    second.emit("end");
  } else {
    second.emit("end");
    third.emit("ready");
  }
  expect(readA).toHaveBeenCalledOnce();
  live.close();
});

it.each([["docs", "docs_drafts"], ["docs"]])("recovers once when replacement refuses a requested subject previously hearing %s", /** A narrowed ready set cannot use the quiet handover. */ async (...heard) => {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  const readPublic = vi.fn();
  const readPrivate = vi.fn();
  live.add(["docs"], readPublic);
  live.add(["docs_drafts"], readPrivate);
  await tick();
  const old = FakeSource.instances[0];
  old.emit("stream", "old-stream");
  old.emit("ready", JSON.stringify(heard));
  readPublic.mockClear();
  readPrivate.mockClear();
  old.emit("expiring", "1000");
  const next = FakeSource.instances[1];
  next.emit("ready", JSON.stringify(["docs"]));
  expect(old.closed).toBe(true);
  expect(readPublic).toHaveBeenCalledOnce();
  expect(readPrivate).toHaveBeenCalledOnce();
  old.emit("end");
  next.emit("ready", JSON.stringify(["docs"]));
  expect(readPublic).toHaveBeenCalledOnce();
  expect(readPrivate).toHaveBeenCalledOnce();
  live.close();
});

it("does not retry a denied recovery read on heartbeat", /** A fallback uses the existing refusal behavior. */ async () => {
  installFakeEventSource();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  let denied = false;
  const read = vi.fn(/** Return a draft until access is revoked. */ async () => {
    if (denied) throw Object.assign(new Error("forbidden"), { status: 403 });
    return "draft";
  });
  const observer = new QueryObserver(client, { queryKey: ["draft"], queryFn: read });
  const stop = observer.subscribe(() => undefined);
  await waitFor(() => expect(observer.getCurrentResult().isSuccess).toBe(true));
  const live = new LiveEvents(client, "/live");
  live.add(["docs_drafts"], ["draft"]);
  await tick();
  const old = FakeSource.instances[0];
  old.emit("stream", "old-stream");
  old.emit("ready");
  await waitFor(() => expect(client.isFetching()).toBe(0));
  denied = true;
  read.mockClear();
  old.emit("expiring", "1000");
  const next = FakeSource.instances[1];
  next.emit("ready", "[]");
  await waitFor(() => expect(observer.getCurrentResult().error).toMatchObject({ status: 403 }));
  next.emit("heartbeat");
  await tick();
  expect(read).toHaveBeenCalledOnce();
  live.close();
  stop();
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
