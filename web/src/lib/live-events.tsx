"use client";

import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { hashKey, useQueryClient, type QueryClient, type QueryFilters, type QueryKey } from "@tanstack/react-query";

import { SEARCH_V2_LIVE_SUBJECT } from "@/data/search-v2-client";
import { API_BASE_URL } from "@/lib/api-base";
import { refusalDelay, retryableStatus } from "@/lib/stream-backoff";

/** A query to invalidate, or a read to run again, when one of its subjects changes; `since` is when a
 *  read-callback's own last read began, and `catchUp` false skips the re-read a newly ready stream asks. */
type Subscription = {
  readonly subjects: ReadonlySet<string>;
  readonly key: QueryKey | (() => void);
  readonly since?: number;
  readonly catchUp: boolean;
  readonly added: number;
};

/** Let reads begun before a change settle before requesting its fresh result. */
export async function afterCurrentQueryReads(client: QueryClient, filters: QueryFilters, read: () => Promise<void>): Promise<void> {
  const running = client.getQueryCache().findAll({ ...filters, fetchStatus: "fetching" });
  if (running.length > 0) await Promise.allSettled(running.map(/** Wait for each in-flight query. */ (query) => query.promise));
  await read();
}

/** What one re-read covers: a changed key's queries, invalidated, or with `exact` one failed
 *  query alone, refetched so a benchmark re-read neither purges results nor messages other tabs. */
type Reread = { readonly queryKey: QueryKey; readonly exact?: boolean };

/** Whether a read's error, from any API client, is a refusal that asking again cannot change.
 *  The `purged` stand-in is not one: no request got that answer. */
function refused(error: unknown): boolean {
  const { status, purged } = (error ?? {}) as { status?: unknown; purged?: unknown };
  return !purged && typeof status === "number" && status >= 400 && !retryableStatus(status);
}

/** One tab's live stream: queries register the subjects they wait on, and a changed
 *  subject invalidates exactly those queries. No timer re-reads anything. */
export class LiveEvents {
  private readonly subscriptions = new Set<Subscription>();
  private stream: EventSource | undefined;
  // An ordinary drain remembers which subjects could still have a queued change.
  private readonly retiring = new Map<EventSource, ReadonlySet<string> | undefined>();
  private drain: EventSource | undefined;
  private readonly drainGaps = new Set<string>();
  private streamSet = "";
  // Subjects the server confirmed it hears, when each last changed, and when each query's read began.
  private readySet = new Set<string>();
  private readyStream: EventSource | undefined;
  private readonly firstReads = new Set<{ subjects: readonly string[]; release: () => void }>();
  // Subjects the last ready left out, which a subscriber asking for no catch-up still re-reads once heard.
  private unheard = new Set<string>();
  private readonly frames = new Map<string, { at: number; revision: number }>();
  private readonly fetchedAt = new Map<string, number>();
  // One gate per query key with a re-read running or waiting, so a change during it reads once after.
  private readonly gates = new Map<string, () => void>();
  private stopCache: (() => void) | undefined;
  private dropped = false;
  private handoverExpiry: string | undefined;
  private waitingForStreamId: EventSource | undefined;
  private handoverOwner: EventSource | undefined;
  private readonly streamIds = new Map<EventSource, string>();
  private handoverReady = false;
  private handoverEnded = false;
  private handoverChanges = new Set<string>();
  private handoverResync = false;
  // One sequence number for all frames and recoveries (a reconnect or resync); a subject keeps its last frame's.
  private revision = 0;
  private recoveryRevision = 0;
  private hidden = false;
  private held = new Set<string>();
  private heldReads = new Set<Subscription>();
  private heldAll = false;
  private scheduled = false;
  // Refused reopens since the last ready stream; each one waits twice as long.
  private refusals = 0;
  private retry: ReturnType<typeof setTimeout> | undefined;

  /** Hold the query client whose reads this stream re-runs; nothing starts until a subscription. */
  constructor(private readonly client: QueryClient, private readonly url = `${API_BASE_URL}/live/stream`) {}

  /** Register one query's subjects; the returned function removes them again. A
   *  subscriber that read before a change its stream already delivered re-reads now. */
  add(
    subjects: readonly string[], key: QueryKey | (() => void), since?: number, catchUp = true,
    coverage?: { revision: number; notified: boolean },
  ): () => void {
    const subscription = { subjects: new Set(subjects), key, since, catchUp, added: Date.now() };
    this.stopCache ??= this.client.getQueryCache().subscribe((event) => {
      if (event.type === "updated" && event.action.type === "fetch") this.fetchedAt.set(event.query.queryHash, Date.now());
      else if (event.type === "removed") this.fetchedAt.delete(event.query.queryHash);
    });
    this.subscriptions.add(subscription);
    // A batch can seed a query without starting its own fetch. Use the batch's coverage for that handoff.
    const missed = coverage
      ? coverage.notified || subjects.some((subject) => this.heardRevision(subject) > coverage.revision)
      : this.missed(subscription);
    if (missed) {
      if (this.hidden) this.heldReads.add(subscription);
      else this.rerun(() => true, subscription);
    }
    this.schedule();
    return () => {
      this.subscriptions.delete(subscription);
      this.heldReads.delete(subscription);
      this.schedule();
    };
  }

  /** A place in one sequence of frames and recoveries: it rises with each frame naming *subject* and
   *  each recovery from a gap, so two in one millisecond differ; a first ready replay raises none. */
  heardRevision(subject: string): number {
    return Math.max(this.frames.get(subject)?.revision ?? 0, this.recoveryRevision);
  }

  /** Whether a change to any of these subjects would be heard now: not while the tab is hidden, nor
   *  between a drop and the ready stream that catches the page up. */
  hearing(subjects: readonly string[]): boolean {
    return !this.hidden && !this.dropped && subjects.every((subject) => this.readySet.has(subject));
  }

  /** Whether a fetch started for this cache key, including one whose cancellation reverted its state. */
  hasStartedRead(hash: string): boolean {
    return this.fetchedAt.has(hash);
  }

  /** Release a first read once the stream answers for its subscribed subjects or cannot cover them. */
  whenSubjectsSettle(subjects: readonly string[], release: () => void): () => void {
    const read = { subjects, release };
    this.firstReads.add(read);
    this.releaseFirstReads();
    return /** Detach a read whose page or deadline moved on. */ () => { this.firstReads.delete(read); };
  }

  /** Wait while any subject still needs a ready frame or the old stream's final events. */
  private releaseFirstReads(): void {
    if (!this.firstReads.size) return;
    const requested = this.streamSet.split("\n");
    /** A wider subscription may still be scheduled while the current stream hears one subject. */
    const pending = (subject: string) => this.stream && requested.includes(subject)
      ? this.readyStream !== this.stream || !!this.handoverOwner && this.readySet.has(subject)
      : this.scheduled && [...this.subscriptions].some(/** Check the next stream. */ (s) => s.subjects.has(subject));
    for (const read of this.firstReads) {
      if (!this.hidden && !this.dropped && read.subjects.some(pending)) continue;
      this.firstReads.delete(read);
      read.release();
    }
  }

  /** Close every stream and forget what it heard; a later add starts afresh, as when a
   *  StrictMode or hidden-then-shown provider runs its effects again on the same instance. */
  close(): void {
    this.stopCache?.();
    this.stopCache = undefined;
    clearTimeout(this.retry);
    this.retire();
    this.stream?.close();
    this.stream = undefined;
    this.streamSet = "";
    this.subscriptions.clear();
    this.readySet = new Set();
    this.readyStream = undefined;
    this.unheard = new Set();
    this.releaseFirstReads();
    this.frames.clear();
    this.fetchedAt.clear();
    this.gates.clear();
    this.dropped = false;
    this.handoverExpiry = undefined;
    this.waitingForStreamId = undefined;
    this.handoverOwner = undefined;
    this.streamIds.clear();
    this.drainGaps.clear();
    this.clearHandover();
    this.recoveryRevision = 0;
    this.hidden = false;
    this.held.clear();
    this.heldReads.clear();
    this.heldAll = false;
    this.refusals = 0;
  }

  /** Keep the stream while the tab is hidden and hold its re-reads; showing the tab re-reads, once,
   *  what changed meanwhile, what a subscriber added while hidden missed, and any read that failed. */
  setHidden(hidden: boolean): void {
    if (hidden === this.hidden) return;
    this.hidden = hidden;
    // Review note: the stream stays open while hidden. The web bridge ends every live stream at its
    // access token's expiry and the reopen re-authorizes each subject, so a revoked reader's frames
    // stop then, hidden or visible (api-transport test "closes an idle authenticated live stream at
    // its token expiry").
    if (hidden) { this.releaseFirstReads(); return; }
    if (this.waitingForStreamId === this.stream && this.stream && this.streamIds.has(this.stream)) {
      this.waitingForStreamId = undefined;
      this.open(true);
    }
    const [all, held, reads] = [this.heldAll, this.held, this.heldReads];
    this.heldAll = false;
    this.held = new Set();
    this.heldReads = new Set();
    const changed = (s: Subscription) => all || reads.has(s) || [...s.subjects].some((subject) => held.has(subject));
    this.rerun(changed);
    this.retryFailed(changed);
  }

  /** Record changed subjects for late subscribers. Dispatch changes and any ready catch-up together. */
  private onChange(subjects?: ReadonlySet<string>, catchUp?: ReadonlySet<Subscription>): void {
    if (subjects?.size) {
      const revision = ++this.revision;
      const at = Date.now();
      for (const subject of subjects) this.frames.set(subject, { at, revision });
    }
    if (this.hidden) {
      if (!subjects) this.heldAll = true;
      else for (const subject of subjects) this.held.add(subject);
      if (catchUp) for (const subscription of catchUp) this.heldReads.add(subscription);
      return;
    }
    this.rerun((s) => !subjects || catchUp?.has(s) || [...s.subjects].some((subject) => subjects.has(subject)));
  }

  /** Recover interrupted drains even for subscriptions that skip the usual catch-up on fresh subjects. */
  private onReady(fresh: ReadonlySet<string>, unheard: ReadonlySet<string>): void {
    const due = new Set([...this.subscriptions].filter((s) => [...s.subjects].some((subject) =>
      fresh.has(subject) && (s.catchUp || unheard.has(subject) || this.readBefore(s)))));
    this.onChange(this.admitted(this.drainGaps), due);
  }

  /** Whether a query began before subscribe, or a function callback carries an explicit `since` timestamp. */
  private readBefore(subscription: Subscription): boolean {
    if (typeof subscription.key === "function") return subscription.since !== undefined;
    return this.client.getQueryCache().findAll({ queryKey: subscription.key })
      .some((query) => (this.fetchedAt.get(query.queryHash) ?? 0) < subscription.added);
  }

  /** Reopen once per tick however many queries mounted or left in it. */
  private schedule(): void {
    if (this.scheduled) return;
    this.scheduled = true;
    queueMicrotask(() => {
      this.scheduled = false;
      this.open();
    });
  }

  /** Ordinary replacements deliver immediately while their predecessor drains.
   *  A token handover switches delivery only after both ready and the old end. */
  private open(force = false): void {
    const subjects = [...new Set([...this.subscriptions].flatMap((s) => [...s.subjects]))].sort();
    const set = subjects.join("\n");
    if (!force && set === this.streamSet && this.stream) return;
    this.waitingForStreamId = undefined;
    if (!force && this.handoverOwner) this.abandonHandover();
    const previous = this.stream;
    if (force) {
      this.handoverOwner = previous;
      // An older stream may hold a change committed before this owner subscribed.
      if (this.retiring.size || this.drainGaps.size) this.handoverResync = true;
    }
    if (force || this.dropped || !subjects.length) {
      this.retire();
      this.drainGaps.clear();
    } else {
      // Preserve the active drain or, during startup, the earliest listener for changes and heartbeats.
      this.retire(this.drain ?? this.retiring.keys().next().value, this.drainGaps);
    }
    const shared = new Set(subjects.filter(/** Keep continuous coverage. */ (subject) => this.readySet.has(subject)));
    const retiringId = previous && (force || (shared.size > 0 && !this.dropped)) ? this.streamIds.get(previous) : undefined;
    this.drain = !force && retiringId ? previous : undefined;
    // Without an id or ready, the previous source cannot prove its queue drained.
    if (previous) this.retiring.set(previous, this.drain || previous !== this.readyStream ? shared : undefined);
    // A narrower request can retire its predecessor before ready. A returning subject needs fresh coverage.
    if (!force) this.readySet = shared;
    this.streamSet = set;
    clearTimeout(this.retry);
    for (const subject of this.frames.keys()) if (!subjects.includes(subject)) this.frames.delete(subject);
    if (subjects.length === 0) {
      this.retire();
      this.stream = undefined;
      this.handoverOwner = undefined;
      this.clearHandover();
      this.readySet = new Set();
      this.readyStream = undefined;
      this.unheard = new Set();
      this.releaseFirstReads();
      return;
    }
    // Review note: no subject bound. The Next bridge refuses near 16 KB (measured: 300 subjects
    // pass, 400 get 431); a 50-row page sends about 2.3 KB, and off-page run groups are capped by
    // a benchmark's groups (largest in production: 84, 2026-11-03). Only an Analyze lineup of
    // about 350 hand-picked run groups would reach it.
    const query = subjects.map((s) => `s=${encodeURIComponent(s)}`).join("&");
    const retire = retiringId ? `&retire=${encodeURIComponent(retiringId)}` : "";
    const stream = new EventSource(`${this.url}?${query}&drain=1${retire}`);
    this.stream = stream;
    this.readyStream = undefined;
    stream.addEventListener("stream", /** Remember the capability used to retire this stream. */ (event: MessageEvent<string>) => {
      this.streamIds.set(stream, event.data);
      if (this.waitingForStreamId === stream && stream === this.stream && !this.hidden) {
        this.waitingForStreamId = undefined;
        this.open(true);
      }
    });
    stream.addEventListener("end", /** The old server has delivered its entire queue. */ () => {
      if (stream !== this.handoverOwner) {
        if (this.retiring.has(stream)) this.closeRetiring(stream);
        return;
      }
      this.handoverEnded = true;
      stream.close();
      this.finishHandover();
    });
    stream.addEventListener("expiring", /** Open a replacement before this credential expires. */ (event: MessageEvent<string>) => {
      if (stream !== this.stream || this.handoverOwner || this.hidden || event.data === this.handoverExpiry) return;
      this.handoverExpiry = event.data;
      if (this.streamIds.has(stream)) this.open(true);
      else this.waitingForStreamId = stream;
    });
    stream.addEventListener("ready", /** Record readiness; a handover also waits for the old stream to drain. */ (event: MessageEvent<string>) => {
      if (stream !== this.stream) return;
      const handover = Boolean(this.handoverOwner);
      if (handover) this.handoverReady = true;
      this.refusals = 0;
      // The server lists only the subjects it kept, so one it refused before counts as new here.
      const heard = JSON.parse(event.data) as string[];
      // A subject this stream newly hears was read before the server listened for it.
      const fresh = new Set(heard.filter((subject) => !this.readySet.has(subject)));
      this.readySet = new Set(heard);
      this.readyStream = stream;
      const unheard = this.unheard;
      this.unheard = new Set(subjects.filter((subject) => !this.readySet.has(subject)));
      if (handover && subjects.some((subject) => !this.readySet.has(subject))) {
        this.abandonHandover();
        this.recoverHandover();
        this.releaseFirstReads();
        return;
      }
      if (!handover) this.retire(this.dropped ? undefined : this.drain, this.drainGaps);
      if (this.dropped) {
        this.recoveryRevision = ++this.revision;
        this.onChange();
        this.dropped = false;
      } else if (fresh.size || this.drainGaps.size) this.onReady(fresh, unheard);
      this.drainGaps.clear();
      if (handover) this.finishHandover();
      this.releaseFirstReads();
    });
    stream.addEventListener("resync", /** Hold or re-read subscriptions after a server-side gap. */ () => {
      if (this.handoverOwner && stream === this.stream) { this.handoverResync = true; return; }
      if (!this.hears(stream)) return;
      if (!this.handoverOwner && this.readyStream === this.stream) this.retire();
      this.recoveryRevision = ++this.revision;
      this.onChange();
    });
    // The server's one heartbeat timer retries a failed read, so a change whose re-read failed
    // is not lost; an API refusal (a 4xx except 408 and 429) is final and is not asked again.
    stream.addEventListener("heartbeat", () => {
      if (!this.hears(stream)) return;
      if (!this.hidden) this.retryFailed();
    });
    stream.onmessage = /** Buffer or record changed subjects for subscribers. */ (event: MessageEvent<string>) => {
      const changed = new Set<string>(JSON.parse(event.data) as string[]);
      if (this.handoverOwner && stream === this.stream) {
        for (const subject of changed) this.handoverChanges.add(subject);
        return;
      }
      if (!this.hears(stream)) return;
      this.onChange(stream !== this.stream && this.readyStream === this.stream ? this.admitted(changed) : changed);
    };
    stream.onerror = /** Recover a dropped stream or an interrupted handover. */ () => {
      this.streamIds.delete(stream);
      if (stream === this.waitingForStreamId) this.waitingForStreamId = undefined;
      if (stream === this.handoverOwner) {
        if (this.handoverEnded) return;
        const ready = this.handoverReady;
        this.abandonHandover();
        if (ready) this.recoverHandover();
        this.releaseFirstReads();
        return;
      }
      if (this.handoverOwner && stream === this.stream) this.abandonHandover();
      if (!this.hears(stream)) return;
      if (stream !== this.stream) {
        const shared = this.retiring.get(stream);
        this.closeRetiring(stream);
        if (shared && this.stream && this.readyStream === this.stream) {
          this.onChange(this.admitted(shared));
          return;
        }
      }
      this.dropped = true;
      this.releaseFirstReads();
      // EventSource retries a dropped connection itself; an HTTP refusal closes it.
      if (stream.readyState === EventSource.CLOSED && stream === this.stream) {
        stream.close();
        this.stream = undefined;
        this.retry = setTimeout(() => this.open(), refusalDelay(this.refusals));
        this.refusals += 1;
      }
    };
  }

  /** Forget buffered overlap once its changes have been applied or a recovery covers them. */
  private clearHandover(): void {
    this.handoverReady = false;
    this.handoverEnded = false;
    this.handoverChanges.clear();
    this.handoverResync = false;
  }

  /** Switch only once the replacement is ready and the old server finished draining. */
  private finishHandover(): void {
    if (!this.handoverOwner || !this.handoverReady || !this.handoverEnded) return;
    this.handoverOwner = undefined;
    this.retire();
    if (this.handoverResync) {
      this.recoveryRevision = ++this.revision;
      this.onChange();
    } else if (this.handoverChanges.size) {
      this.onChange(this.handoverChanges);
    }
    this.clearHandover();
    this.releaseFirstReads();
  }

  /** A missing end leaves a gap; the next ready, or the ready replacement, reads once. */
  private abandonHandover(): void {
    this.handoverOwner = undefined;
    this.dropped = true;
    this.clearHandover();
  }

  /** Recover immediately when the replacement was already ready before the old stream failed. */
  private recoverHandover(): void {
    this.retire();
    this.recoveryRevision = ++this.revision;
    this.onChange();
    this.dropped = false;
    this.clearHandover();
  }

  /** The handover has one event owner; otherwise active and retiring streams both carry changes. */
  private hears(stream: EventSource): boolean {
    return this.handoverOwner ? stream === this.handoverOwner : stream === this.stream || this.retiring.has(stream);
  }

  /** Late frames and drain failures apply only to subjects the replacement admitted. */
  private admitted(subjects: ReadonlySet<string>): Set<string> {
    return new Set([...subjects].filter(/** Omit subjects that left. */ (subject) => this.readySet.has(subject)));
  }

  /** Stop an old source, including its automatic reconnect. */
  private closeRetiring(old: EventSource): void {
    if (old === this.drain) this.drain = undefined;
    old.close();
    this.streamIds.delete(old);
    this.retiring.delete(old);
  }

  /** Close superseded sources and remember any unfinished subjects needing recovery. */
  private retire(keep?: EventSource, gaps?: Set<string>): void {
    for (const [old, shared] of this.retiring) {
      if (old === keep) continue;
      if (gaps && shared) for (const subject of shared) gaps.add(subject);
      this.closeRetiring(old);
    }
  }

  /** Whether a frame for one of the subscription's subjects arrived after its read began.
   *  A read begun in the frame's own millisecond is the frame's re-read and already current. */
  private missed(subscription: Subscription): boolean {
    const changed = Math.max(0, ...[...subscription.subjects].map((subject) => this.frames.get(subject)?.at ?? 0));
    if (changed === 0) return false;
    if (typeof subscription.key === "function") return (subscription.since ?? 0) < changed;
    return this.client.getQueryCache().findAll({ queryKey: subscription.key })
      .some((query) => (this.fetchedAt.get(query.queryHash) ?? 0) < changed);
  }

  /** The mounted queries of this subscription that failed for a reason a retry can fix. */
  // Review note: a failed background refetch keeps its data but still sets `status: "error"`
  // (query-core 5.104.4's reducer), so it is retried here too. Test: "re-reads a read that
  // failed on the server's next heartbeat". A query nobody mounts is skipped, as a retry
  // refetches only mounted ones. Test: "ignores a failed read nobody mounts".
  private failed(subscription: Subscription) {
    if (typeof subscription.key === "function") return [];
    return this.client.getQueryCache().findAll({ queryKey: subscription.key, type: "active" }).filter(({ state }) =>
      state.status === "error" && state.fetchStatus === "idle" && !refused(state.error));
  }

  /** Re-read each failed query alone, so no refused neighbor is asked; a query under a `changed`
   *  subscription's key is left to that key's own re-read. */
  private retryFailed(changed: (s: Subscription) => boolean = () => false): void {
    const covered = new Set([...this.subscriptions].filter(changed).flatMap((s) =>
      typeof s.key === "function" ? [] : this.client.getQueryCache().findAll({ queryKey: s.key })).map((query) => query.queryHash));
    const queries = new Map([...this.subscriptions].flatMap((s) => this.failed(s)).map((query) => [query.queryHash, query.queryKey]));
    for (const [hash, queryKey] of queries) if (!covered.has(hash)) this.gate(`=${hash}`, { queryKey, exact: true })();
  }

  /** Re-read every matching subscription once: run its read, or re-read its key, once per key. */
  private rerun(matches: (s: Subscription) => boolean, only?: Subscription): void {
    const keys = new Map<string, QueryKey>();
    for (const subscription of only ? [only] : this.subscriptions) {
      if (!matches(subscription)) continue;
      if (typeof subscription.key === "function") subscription.key();
      else keys.set(hashKey(subscription.key), subscription.key);
    }
    for (const [hash, queryKey] of keys) this.gate(hash, { queryKey })();
  }

  /** The filter's one-at-a-time re-read, shared by its callers and held only while it has work. */
  private gate(hash: string, filters: Reread): () => void {
    const held = this.gates.get(hash);
    if (held) return held;
    const gate = oneAtATime((covered) => this.reread(filters, covered), () => {
      if (this.gates.get(hash) === gate) this.gates.delete(hash);
    });
    this.gates.set(hash, gate);
    return gate;
  }

  /** Read the matching queries after any read already running, which began before this call:
   *  restarting it abandons work the server keeps doing, and joining it would lose the change. */
  private reread(filters: Reread, covered: () => void): Promise<void> {
    return afterCurrentQueryReads(this.client, filters, /** Cover only changes waiting when the new read starts. */ () => {
      covered();
      if (filters.exact) return this.client.refetchQueries({ ...filters, type: "active" }, { cancelRefetch: false });
      return this.client.invalidateQueries(filters, { cancelRefetch: false });
    });
  }
}

const LiveEventsContext = createContext<LiveEvents | null>(null);

/** Mount one live stream for the tab, inside the query client. */
export function LiveEventsProvider({ children }: { children: ReactNode }) {
  const client = useQueryClient();
  const [live] = useState(() => new LiveEvents(client));
  useEffect(() => {
    // A hidden tab keeps its stream; its changes wait until the tab is shown.
    const onVisibility = () => live.setHidden(document.visibilityState === "hidden");
    onVisibility();
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      live.close();
    };
  }, [live]);
  return <LiveEventsContext.Provider value={live}>{children}</LiveEventsContext.Provider>;
}

/** One query a page keeps live: the subjects it waits on, the key re-read when one changes, and
 *  `catchUp` false where a newly ready stream need not re-read it. */
export type LiveRead = {
  readonly subjects: readonly (string | false | null | undefined)[];
  readonly queryKey: QueryKey;
  readonly catchUp?: boolean;
};

/** Re-read `queryKey` when any of these subjects changes; empty or falsy entries subscribe to nothing. */
export function useLiveSubjects(subjects: LiveRead["subjects"], queryKey: QueryKey, catchUp = true): void {
  useLiveReads([{ subjects, queryKey, catchUp }]);
}

/** Re-read each query on its own subjects only, as `useLiveSubjects` does for one: a list of
 *  queries (`useQueries`) keeps one subscription per query, so one's change re-reads no other. */
export function useLiveReads(reads: readonly LiveRead[]): void {
  const live = useContext(LiveEventsContext);
  const named = reads
    .map(({ subjects, queryKey, catchUp = true }) => ({
      subjects: [...new Set(subjects.filter((s): s is string => typeof s === "string" && s.length > 0))].sort(),
      queryKey,
      catchUp,
    }))
    .filter(({ subjects }) => subjects.length > 0);
  const signature = JSON.stringify(named);
  useEffect(() => {
    if (!live || named.length === 0) return;
    const stops = named.map(({ subjects, queryKey, catchUp }) => live.add(subjects, queryKey, undefined, catchUp));
    return () => { for (const stop of stops) stop(); };
    // The signature carries every subject and key; their identities change every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [live, signature]);
}

/** Re-read *queryKey* once the owner's leaderboard page is stored, while the page it holds is Building. */
export function useBuildingWake(page: { readonly building?: boolean } | undefined, ownerId: string, queryKey: QueryKey): void {
  useLiveSubjects([page?.building && liveSubject.leaderboard(ownerId)], queryKey);
}

/** The tab's live stream, for code that subscribes outside a component's lifetime. */
export function useLiveEvents(): LiveEvents | null {
  return useContext(LiveEventsContext);
}

/** Run `read` one call at a time; a call landing mid-read runs it once more after, so an older reply never lands last. `read`
 *  handles its own errors and calls `covered` as its request starts, which answers every earlier call; `idle` runs when none waits. */
export function oneAtATime(read: (covered: () => void) => Promise<void>, idle?: () => void): () => void {
  let reading = false;
  let again = false;
  const run = (): void => {
    if (reading) {
      again = true;
      return;
    }
    reading = true;
    again = false;
    void read(() => { again = false; }).finally(() => {
      reading = false;
      if (again) run();
      else idle?.();
    });
  };
  return run;
}

/** What `readUntil` waits on: `since` is when the caller's own last read began, and an
 *  aborted `signal` drops the subscription and rejects with its reason. */
export type ReadUntilOptions<T> = {
  readonly subjects: readonly string[];
  readonly read: () => Promise<T>;
  readonly done: (value: T) => boolean;
  readonly deadlineMs: number | null;
  readonly timeout: () => Error;
  readonly cancelled: () => boolean;
  readonly since: number;
  readonly signal?: AbortSignal;
  /** Called once with a function that reads one more time, through the same gate, as a change would. */
  readonly onReread?: (run: () => void) => void;
};

/** Read again on each change to the subjects (and once the stream confirms it listens)
 *  until `done` or `cancelled()` holds; reject at a set deadline or on abort. */
export function readUntil<T>(live: LiveEvents | null, options: ReadUntilOptions<T>): Promise<T> {
  const { subjects, read, done, deadlineMs, timeout, cancelled, since, signal, onReread } = options;
  return new Promise<T>((resolve, reject) => {
    if (signal?.aborted) return reject(signal.reason);
    let settled = false;
    const finish = (settle: () => void) => {
      if (settled) return;
      settled = true;
      clearTimeout(deadline);
      signal?.removeEventListener("abort", aborted);
      stop?.();
      settle();
    };
    const aborted = () => finish(() => reject(signal?.reason));
    const attempt = oneAtATime(async () => {
      if (settled) return;
      try {
        const value = await read();
        if (cancelled() || done(value)) finish(() => resolve(value));
      } catch (error: unknown) {
        finish(() => reject(error));
      }
    });
    onReread?.(attempt);
    signal?.addEventListener("abort", aborted, { once: true });
    const deadline = deadlineMs === null ? undefined : setTimeout(() => finish(() => reject(timeout())), deadlineMs);
    const stop = live?.add(subjects, attempt, since);
  });
}

/** Subject names, written once so a page never builds one by hand. */
export const liveSubject = {
  job: (id: string | null | undefined) => (id ? `job:${id}` : null),
  /** A run's stage, cancel request, error or finish moving, which its row re-reads REST for; any other status move sends nothing. */
  jobStage: (id: string | null | undefined) => (id ? `job_stage:${id}` : null),
  /** A running job's log grew, which only its open log re-reads. */
  jobLog: (id: string | null | undefined) => (id ? `job_log:${id}` : null),
  trial: (id: string | null | undefined) => (id ? `trial:${id}` : null),
  runGroup: (id: string | null | undefined) => (id ? `run_group:${id}` : null),
  /** A write that can change the group's retry state: a slot's status, failure or cancel, a
   *  retry decided or landing, a trial or grade, the group's cancel or reopen; never a stage or cost tick. */
  runGroupRetry: (id: string | null | undefined) => (id ? `run_group_retry:${id}` : null),
  /** A verdict changed in this group's comparison. */
  runGroupVerdicts: (id: string | null | undefined) => (id ? `run_group_verdicts:${id}` : null),
  analysis: (id: string | null | undefined) => (id ? `analysis:${id}` : null),
  /** Reports created, finished or deleted on a benchmark or dataset, for any authorized viewer. */
  benchmarkAnalyses: (id: string | null | undefined) => (id ? `benchmark_analyses:${id}` : null),
  /** A task version's or draft's Harbor checks card: a run queued, or its lines recorded. */
  harborChecks: (id: string | null | undefined) => (id ? `harbor_checks:${id}` : null),
  /** The viewer's own jobs, runs, run groups and analyses. */
  user: (id: string | null | undefined) => (id ? `user:${id}` : null),
  /** The viewer's runs appearing, finishing or going, which is all a run list shows. */
  userRuns: (id: string | null | undefined) => (id ? `user_runs:${id}` : null),
  /** The viewer's durable call-record deletion changed. */
  gatewayCallDeletion: (id: string | null | undefined) => (id ? `gateway_call_deletion:${id}` : null),
  /** The viewer's indexed gateway call records changed (owner-only, ADR-0029). */
  gatewayCalls: (id: string | null | undefined) => (id ? `gateway_calls:${id}` : null),
  /** A stored credential changed, so the owner's vault re-reads its metadata. */
  credentials: (id: string | null | undefined) => (id ? `credentials:${id}` : null),
  endpoints: (id: string | null | undefined) => (id ? `endpoints:${id}` : null),
  listings: (id: string | null | undefined) => (id ? `listings:${id}` : null),
  repoImports: (id: string | null | undefined) => (id ? `repo_imports:${id}` : null),
  /** A trace folder renamed, shared, unshared or deleted, or a group in it deleted; a writer that adds
   *  a group or moves its status must send it too. */
  traceFolder: (id: string | null | undefined) => (id ? `trace_folder:${id}` : null),
  /** A workflow run or one of its sessions started, ended, reopened or received a new batch. */
  traceRun: (id: string | null | undefined) => (id ? `trace_run:${id}` : null),
  /** The viewer's trace folder list: a folder created, renamed, deleted, shared or unshared. */
  traceFolders: (id: string | null | undefined) => (id ? `trace_folders:${id}` : null),
  /** Anything in a workflow's refinement changed: a setting, a switch, an event or one of its rounds, for
   *  whoever may read the workflow; the server checks at each delivery. */
  refinement: (workflowId: string | null | undefined) => (workflowId ? `refinement:${workflowId}` : null),
  /** A readable workflow's saved refinements changed. The stream names the viewer alone. */
  refinementCards: (id: string | null | undefined) => (id ? `refinement_cards:${id}` : null),
  /** One round of that workflow changed, or something its page shows beside it. */
  refinementRound: (workflowId: string | null | undefined, round: string | null | undefined) =>
    workflowId && round ? `refinement:${workflowId}:${round}` : null,
  /** One of the viewer's own evals changed; which one is not said. */
  refinementEvals: (id: string | null | undefined) => (id ? `refinement_evals:${id}` : null),
  /** The model list an owner shares across their workflows. */
  refinementModels: (id: string | null | undefined) => (id ? `refinement_models:${id}` : null),
  /** Fires when a benchmark's or dataset's leaderboard page is stored, or a held score mark is
   *  written on a dataset's rounds header mid-run; a Building page waits on it. */
  leaderboard: (id: string | null | undefined) => (id ? `leaderboard:${id}` : null),
  /** A custom benchmark's groups or members changed, for any viewer who may read it; the server checks at each delivery. */
  benchmarkGroups: (id: string | null | undefined) => (id ? `benchmark_groups:${id}` : null),
  /** A saved comparison changed. Recipient-scoped notices reach only that account. */
  comparisonDefinition: (id: string, recipient?: string) =>
    id ? (recipient === undefined ? `comparison_definition:${id}` : recipient ? `comparison_definition:${id}:${recipient}` : null) : null,
  scores: "scores",
  laneReadiness: "lane_readiness",
  /** A platform gateway listing a background refresh replaced after the roster or judge read answered. */
  platformModels: "platform_models",
  pipelines: "pipelines",
  /** Any change to a published benchmark, or its unpublish. */
  community: "community",
  /** The owner's Settings > Activity counts: work starting or ending, and plugin launches. */
  activity: "activity",
  /** An admin turned the collecting of refinement sessions on or off. */
  refinementSessions: "refinement_sessions",
  /** Ranked search index publication or access revision changed. */
  searchV2: SEARCH_V2_LIVE_SUBJECT,
} as const;
