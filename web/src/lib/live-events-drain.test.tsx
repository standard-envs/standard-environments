import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { LiveEvents } from "./live-events";
import { FakeSource, installFakeEventSource } from "./live-events.test-support";

/** Wait until the live client opens its next stream. */
const tick = () => new Promise<void>(/** Resolve after the queued open. */ (resolve) => queueMicrotask(resolve));

afterEach(/** Restore the browser's EventSource. */ () => { vi.unstubAllGlobals(); });

it("delivers a queued folder change after adding a run subject", /** The second run committed before the replacement subscribed. */ async () => {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  const folder = "trace_folder:00000000-0000-4000-8000-000000000001";
  const stored: string[] = [];
  const reads: string[][] = [];
  live.add([folder], /** Snapshot the runs the list can see. */ () => { reads.push([...stored]); });
  await tick();
  const old = FakeSource.instances[0];
  old.emit("stream", "00000000-0000-4000-8000-000000000002");
  old.emit("ready");
  stored.push("A");
  old.changed([folder]);
  live.add(["trace_run:00000000-0000-4000-8000-000000000003"], vi.fn<() => void>());
  stored.push("B");
  await tick();
  const replacement = FakeSource.instances[1];
  replacement.emit("stream", "00000000-0000-4000-8000-000000000004");
  replacement.emit("ready");
  expect(reads).toEqual([[], ["A"]]);
  if (!old.closed) old.changed([folder]);
  expect(reads).toEqual([[], ["A"], ["A", "B"]]);
  old.emit("end");
  expect(old.closed).toBe(true);
  live.close();
});

/** Open a stream and request a wider one, leaving both responses under the test's control. */
async function widening() {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  const shared = vi.fn();
  const added = vi.fn();
  live.add(["job:a"], shared);
  await tick();
  const first = FakeSource.instances[0];
  first.emit("stream", "first");
  first.emit("ready");
  shared.mockClear();
  live.add(["job:b"], added);
  await tick();
  return { live, first, second: FakeSource.instances[1], shared, added };
}

it.each(["ready", "end"])("drains a quiet swap with %s first", /** Adding ten rows needs one replacement and no list refresh. */ async (order) => {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  const list = vi.fn();
  const rows = vi.fn();
  live.add(["trace_folder:a"], list);
  await tick();
  const first = FakeSource.instances[0];
  first.emit("stream", "first");
  first.emit("ready");
  for (let i = 0; i < 10; i++) live.add([`trace_run:${i}`], rows);
  await tick();
  expect(FakeSource.instances).toHaveLength(2);
  const second = FakeSource.instances[1];
  expect(second.url).toContain("retire=first");
  second.emit("stream", "second");
  if (order === "end") first.emit("end");
  second.emit("ready");
  if (order === "ready") first.emit("end");
  expect(first.closed).toBe(true);
  expect(list).toHaveBeenCalledOnce();
  expect(rows).toHaveBeenCalledTimes(10);
  live.close();
});

it.each(["before", "after"])("opens past an unnamed stream when its predecessor ends %s the next change", /** B can be the sole holder of a change. */ async (order) => {
  const { live, first, second, shared, added } = await widening();
  if (order === "before") first.emit("end");
  const newest = vi.fn();
  live.add(["job:c"], newest);
  await tick();
  expect(FakeSource.instances).toHaveLength(3);
  const third = FakeSource.instances[2];
  expect(third.url).toContain("job%3Ac");
  expect(third.url).not.toContain("retire=");
  if (order === "after") first.emit("end");
  expect(shared).not.toHaveBeenCalled();
  third.emit("stream", "third");
  third.emit("ready");
  expect(second.closed).toBe(true);
  expect(shared).toHaveBeenCalledOnce();
  expect(added).toHaveBeenCalledOnce();
  expect(newest).toHaveBeenCalledOnce();
  third.changed(["job:c"]);
  expect(newest).toHaveBeenCalledTimes(2);
  live.close();
});

it("combines recovery and catch-up for one subscription at ready", /** A list listens to a shared subject and a new one. */ async () => {
  const { live, first, shared } = await widening();
  first.emit("end");
  const list = vi.fn();
  const quiet = vi.fn();
  live.add(["job:a", "job:c"], list);
  live.add(["job:c"], quiet, undefined, false);
  await tick();
  const third = FakeSource.instances[2];
  third.emit("stream", "third");
  third.emit("ready");
  expect(shared).toHaveBeenCalledOnce();
  expect(list).toHaveBeenCalledOnce();
  expect(quiet).not.toHaveBeenCalled();
  expect(live.heardRevision("job:a")).toBeGreaterThan(0);
  expect(live.heardRevision("job:c")).toBe(0);
  live.close();
});

it("drains a named middle stream before its ready", /** Its queued frame still arrives after the third stream is ready. */ async () => {
  const { live, first, second, shared } = await widening();
  first.emit("end");
  second.emit("stream", "second");
  live.add(["job:c"], vi.fn<() => void>());
  await tick();
  const third = FakeSource.instances[2];
  expect(third.url).toContain("retire=second");
  third.emit("stream", "third");
  third.emit("ready");
  expect(shared).not.toHaveBeenCalled();
  second.changed(["job:a"]);
  second.emit("end");
  expect(shared).toHaveBeenCalledOnce();
  live.close();
});

it("recovers a failed unnamed predecessor on ready", /** An earlier failure still leaves the new subscriptions active. */ async () => {
  const { live, second, shared } = await widening();
  live.add(["job:c"], vi.fn<() => void>());
  await tick();
  expect(FakeSource.instances).toHaveLength(3);
  second.onerror?.();
  const third = FakeSource.instances[2];
  expect(third.url).toContain("job%3Ac");
  third.emit("ready");
  expect(shared).toHaveBeenCalledOnce();
  live.close();
});

it("recovers only shared subjects if a draining source fails after ready", /** No later ready is needed for recovery. */ async () => {
  const { live, first, second, shared, added } = await widening();
  second.emit("stream", "second");
  second.emit("ready");
  added.mockClear();
  first.onerror?.();
  first.onerror?.();
  expect(first.closed).toBe(true);
  expect(shared).toHaveBeenCalledOnce();
  expect(added).not.toHaveBeenCalled();
  expect(live.heardRevision("job:a")).toBeGreaterThan(0);
  expect(live.heardRevision("job:b")).toBe(0);
  live.close();
});

it("recovers a missing end on the following swap and releases superseded drains", /** A failed marker cannot accumulate old connections. */ async () => {
  const { live, first, second, shared, added } = await widening();
  second.emit("stream", "second");
  second.emit("ready");
  second.changed(["job:b"]);
  expect(added).toHaveBeenCalledTimes(2);
  expect(first.closed).toBe(false);
  live.add(["job:c"], vi.fn<() => void>());
  await tick();
  const third = FakeSource.instances[2];
  third.emit("stream", "third");
  expect(first.closed).toBe(false);
  third.emit("ready");
  expect(first.closed).toBe(true);
  expect(second.closed).toBe(false);
  expect(shared).toHaveBeenCalledOnce();
  expect(added).toHaveBeenCalledTimes(2);
  live.add(["job:d"], vi.fn<() => void>());
  await tick();
  const fourth = FakeSource.instances[3];
  fourth.emit("stream", "fourth");
  fourth.emit("ready");
  expect(second.closed).toBe(true);
  expect(third.closed).toBe(false);
  expect(added).toHaveBeenCalledTimes(3);
  fourth.emit("resync");
  expect(third.closed).toBe(true);
  live.close();
  expect(fourth.closed).toBe(true);
});

it("recovers an ordinary drain ignored during token renewal", /** The token owner cannot prove an earlier stream drained. */ async () => {
  const { live, first, second, shared } = await widening();
  second.emit("stream", "second");
  second.emit("ready");
  second.emit("expiring", "1000");
  const third = FakeSource.instances[2];
  expect(third.url).toContain("retire=second");
  first.changed(["job:a"]);
  third.emit("ready");
  expect(shared).not.toHaveBeenCalled();
  second.emit("end");
  expect(first.closed).toBe(true);
  expect(shared).toHaveBeenCalledOnce();
  live.close();
});

it("keeps the refusal backoff when a swap fails before its id", /** A refused replacement cannot immediately retry itself. */ async () => {
  const { live, second } = await widening();
  vi.useFakeTimers();
  try {
    second.readyState = FakeSource.CLOSED;
    second.onerror?.();
    await vi.advanceTimersByTimeAsync(1_999);
    expect(FakeSource.instances).toHaveLength(2);
    await vi.advanceTimersByTimeAsync(501);
    expect(FakeSource.instances).toHaveLength(3);
  } finally {
    live.close();
    vi.useRealTimers();
  }
});

it("ignores an old frame for a subject the replacement omitted", /** An earlier admission cannot restore a refused subscription. */ async () => {
  const { live, first, second, shared } = await widening();
  second.emit("stream", "second");
  second.emit("ready", JSON.stringify(["job:b"]));
  first.changed(["job:a"]);
  expect(shared).not.toHaveBeenCalled();
  expect(live.heardRevision("job:a")).toBe(0);
  second.emit("ready");
  expect(shared).toHaveBeenCalledOnce();
  live.close();
});

it("recovers the oldest drain across rapid swaps", /** A new subscription can start before the earlier overlap settles. */ async () => {
  const { live, first, second, shared } = await widening();
  second.emit("stream", "second");
  live.add(["job:c"], vi.fn<() => void>());
  await tick();
  const third = FakeSource.instances[2];
  third.emit("stream", "third");
  live.add(["job:d"], vi.fn<() => void>());
  await tick();
  expect(FakeSource.instances).toHaveLength(4);
  expect(first.closed).toBe(true);
  expect(second.closed).toBe(false);
  expect(FakeSource.instances[3].url).toContain("retire=third");
  second.emit("end");
  third.emit("end");
  expect(shared).not.toHaveBeenCalled();
  FakeSource.instances[3].emit("ready");
  expect(shared).toHaveBeenCalledOnce();
  live.close();
  expect(FakeSource.instances.every(/** No automatic reconnect after teardown. */ (source) => source.closed)).toBe(true);
});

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

it("holds a first read until the new subject is covered", /** A late registration must also wait for its subject. */ async () => {
  const { live, second } = await widening();
  const release = vi.fn();
  live.add(["job:c"], vi.fn<() => void>());
  await tick();
  live.whenSubjectsSettle(["job:c"], release);
  expect(release).not.toHaveBeenCalled();
  second.emit("stream", "second");
  await tick();
  expect(release).not.toHaveBeenCalled();
  FakeSource.instances[2].emit("ready");
  expect(release).toHaveBeenCalledOnce();
  live.close();
});

it("keeps subscribing even if no stream replies", /** A stalled connection must not delay another subject. */ async () => {
  installFakeEventSource();
  const live = new LiveEvents(new QueryClient(), "/live");
  const read = vi.fn();
  for (const subject of ["job:a", "job:b", "job:c", "job:d", "job:e"]) {
    live.add([subject], read);
    await tick();
    expect(FakeSource.instances.at(-1)?.url).toContain(encodeURIComponent(subject));
  }
  expect(FakeSource.instances[0].closed).toBe(false);
  expect(FakeSource.instances.filter(/** Count the remaining sources. */ (source) => !source.closed)).toHaveLength(3);
  FakeSource.instances.at(-1)?.emit("ready");
  expect(read).toHaveBeenCalledTimes(5);
  live.close();
});
