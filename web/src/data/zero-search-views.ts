"use client";

import type { QueryRequest, QueryResultType, ReadonlyJSONValue, Zero } from "@rocicorp/zero";
import { useEffect, useRef, useState } from "react";

import type { Schema, SyncContext } from "../../../services/zero/src/schema";

type Input = ReadonlyJSONValue | undefined;
export type SearchRead = <Table extends keyof Schema["tables"] & string, In extends Input, Out extends Input, Row>(
  request: QueryRequest<Table, In, Out, Schema, Row, SyncContext>,
) => QueryResultType<typeof request.query> | undefined;

type View = { stop: () => void; data?: unknown; failed: boolean };
type Select<T> = (read: SearchRead, key: string) => T | undefined;
type Answer<T> = { data?: T; failed: boolean; expanding?: boolean };
export type SearchConnection = { zero: Zero<Schema>; epoch: number };

/** Keep a named view while its arguments are wanted, even when another word or page changes. */
function searchViews<T>(zero: Zero<Schema>, select: Select<T>, publish: (key: string, answer: Answer<T>) => void) {
  const views = new Map<string, View>();
  let current: string | undefined;
  let previous: string | undefined;
  let answered: string | undefined;
  let scheduled = false;
  let reading = false;
  /** Batch sibling listener updates after a Zero delivery. */
  function changed() {
    if (scheduled || reading) return;
    scheduled = true;
    queueMicrotask(/** Re-evaluate the latest selection after synchronous notifications settle. */ () => {
      scheduled = false;
      update(current, previous);
    });
  }
  /** Close retired views before accepting another event from them. */
  function releaseUnused(keep: (id: string, view: View) => boolean) {
    for (const [id, view] of views) {
      if (keep(id, view)) continue;
      views.delete(id);
      view.stop();
    }
  }
  /** Evaluate one selection, including any boundaries that a live ordinal page moved. */
  function update(key?: string, previousKey?: string, retry = false) {
    if (retry) releaseUnused(/** Retain complete answers during Retry. */ (_, view) => view.data !== undefined);
    current = key;
    previous = previousKey;
    if (answered !== key && answered !== previous) answered = undefined;
    const wanted = new Set<string>();
    if (key === undefined) return releaseUnused(() => false);
    let failed = false;
    /** Return complete rows for this exact wire request, subscribing on first use. */
    const read: SearchRead = (request) => {
      const id = JSON.stringify([request.query.queryName, request.args]);
      wanted.add(id);
      let entry = views.get(id);
      if (!entry) {
        const view = zero.materialize(request, { ttl: 0 });
        const held: View = { failed: false, stop: () => view.destroy() };
        views.set(id, held);
        const stop = view.addListener(/** An empty complete result replaces any prior rows. */ (data, status) => {
          if (views.get(id) !== held) return;
          held.failed = status === "error";
          held.data = status === "complete" ? structuredClone(data) : undefined;
          changed();
        });
        held.stop = () => { stop(); view.destroy(); };
        entry = held;
      }
      failed ||= entry.failed;
      return entry.data as QueryResultType<typeof request.query> | undefined;
    };
    reading = true;
    try {
      let data = select(read, key);
      // Re-read the smaller window from live views until the larger one answers.
      const expanding = data === undefined && previousKey !== undefined && previousKey !== key && previousKey === answered;
      if (expanding) data = select(read, previousKey);
      if (data === undefined) answered = undefined;
      else if (!expanding) answered = key;
      publish(key, { data, failed, expanding });
    } catch {
      answered = undefined;
      wanted.clear();
      publish(key, { failed: true });
    } finally {
      reading = false;
      releaseUnused(id => wanted.has(id));
    }
  }
  return update;
}

/** Isolate each connection's subscription set and suppress answers from earlier selections. */
export function useSearchViews<T>(
  connection: SearchConnection | undefined, key: string | undefined, select: Select<T>, attempt: number, previousKey?: string,
): Answer<T> {
  const lastAttempt = useRef(attempt);
  const update = useRef<ReturnType<typeof searchViews<T>>>(undefined);
  const [answer, setAnswer] = useState<Answer<T> & { connection: SearchConnection; key: string }>();
  const current = answer?.connection === connection && answer?.key === key;
  const expanding = answer && answer.connection === connection && answer.key === previousKey && !answer.expanding;
  if (answer && !current && !expanding) setAnswer(undefined);
  useEffect(/** Discard listeners on disable, reconnect or client replacement. */ () => {
    if (!connection) return;
    const run = searchViews(connection.zero, select, (key, value) => setAnswer({ connection, key, ...value }));
    update.current = run;
    return () => { update.current = undefined; run(); };
  }, [connection, select]);
  useEffect(/** Retain common requests when only the selection changed. */ () => {
    update.current?.(key, previousKey, attempt !== lastAttempt.current);
    lastAttempt.current = attempt;
  }, [connection, key, select, attempt, previousKey]);
  if (answer && current) return answer;
  return expanding ? { ...answer, expanding: true } : { failed: false };
}
