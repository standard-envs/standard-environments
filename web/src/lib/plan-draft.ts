"use client";

import { useRef, useState } from "react";

/** A comment typed on a plan's point and not yet saved. */
export interface Typed {
  readonly text: string;
  /** The saved comment when typing began, so that a change made since then shows. */
  readonly base: string;
}

/** Where one person's unsaved comments on one round are kept in this browser. */
function prefix(userId: string, roundId: string): string {
  return `ge.plan-comment.v1:${encodeURIComponent(userId)}:${encodeURIComponent(roundId)}:`;
}

/** *stored* read back as what was typed, or null where it is something else. */
function parse(stored: string | null): Typed | null {
  const value: unknown = JSON.parse(stored ?? "null");
  if (typeof value !== "object" || value === null) return null;
  const { text, base } = value as Record<string, unknown>;
  return typeof text === "string" && typeof base === "string" ? { text, base } : null;
}

/** What is kept for the point *item*, or null when there is nothing or storage is off. */
function readKept(userId: string, roundId: string, item: string): Typed | null {
  try {
    return parse(window.localStorage.getItem(prefix(userId, roundId) + item));
  } catch {
    return null;
  }
}

/** Everything kept of one round, by point. */
function readRound(userId: string, roundId: string): ReadonlyMap<string, Typed> {
  const found = new Map<string, Typed>();
  try {
    const start = prefix(userId, roundId);
    for (let at = 0; at < window.localStorage.length; at += 1) {
      const key = window.localStorage.key(at);
      if (!key?.startsWith(start)) continue;
      const kept = readKept(userId, roundId, key.slice(start.length));
      if (kept) found.set(key.slice(start.length), kept);
    }
  } catch {
    // Storage is off: the page still holds what is typed while it is open.
  }
  return found;
}

/** Keep *typed* for the point *item*; null removes it. */
function keep(userId: string, roundId: string, item: string, typed: Typed | null): void {
  const slot = prefix(userId, roundId) + item;
  try {
    if (typed) window.localStorage.setItem(slot, JSON.stringify(typed));
    else window.localStorage.removeItem(slot);
  } catch {
    // A full store must not keep older words, which a later focus would read back over newer ones.
    try {
      window.localStorage.removeItem(slot);
    } catch {
      // Storage is off altogether.
    }
  }
}

/** Whether the kept copy for *item* is *words* or nothing: anything else was typed in another tab. */
function keeps(userId: string, roundId: string, item: string, words: string | undefined): boolean {
  const kept = readKept(userId, roundId, item);
  return !kept || kept.text === words;
}

/** The unsaved comments of one person on one round, held by the page and kept in the browser until saved. */
export function useTypedComments(userId: string, roundId: string) {
  const [held, setHeld] = useState(() => readRound(userId, roundId));
  // The same map, for a change made before the page draws again: the browser's copy is written outside React.
  const latest = useRef(held);
  // What this page has sent: a saved comment that reads so is its own, not a change made since.
  const [sent, setSent] = useState<ReadonlySet<string>>(new Set());

  /** Replace what is held for *item* with what *next* makes of it; only *typing* writes over another tab. */
  const update = (item: string, next: (now: Typed | undefined) => Typed | null, typing = false) => {
    const mine = latest.current.get(item);
    const typed = next(mine);
    if (typing || keeps(userId, roundId, item, mine?.text)) keep(userId, roundId, item, typed);
    const map = new Map(latest.current);
    if (typed) map.set(item, typed);
    else map.delete(item);
    latest.current = map;
    setHeld(map);
  };

  return {
    /** The points with something typed. */
    items: [...held.keys()],
    /** What is typed on *item*, if anything. */
    of: (item: string) => held.get(item),
    /** Hold *text* for *item*; *saved* is what typing started from. */
    type: (item: string, text: string, saved: string) =>
      update(item, (now) => ({ text, base: now?.base ?? saved }), true),
    /** Let go of what is typed on *item*, on the page and in the browser. */
    drop: (item: string) => update(item, () => null),
    /** Remove the copy kept in the browser; the page goes on showing the text. */
    forget: (item: string) => {
      if (keeps(userId, roundId, item, held.get(item)?.text)) keep(userId, roundId, item, null);
    },
    /** Take what another tab has kept for this point since. */
    // Review finding shown invalid: two tabs with different words on one point share one slot, and
    // the last typed wins on purpose, so a tab doesn't write older words over newer ones.
    reread: (item: string) => {
      const kept = readKept(userId, roundId, item);
      if (kept) update(item, () => kept);
    },
    /** Note that this page sent *text* for *item*. */
    sending: (item: string, text: string) => setSent((now) => new Set(now).add(`${item}\n${text}`)),
    /** Whether this page sent *text* for *item*. */
    wasSent: (item: string, text: string) => sent.has(`${item}\n${text}`),
    /** *text* is now the saved comment: forget it, or count what was typed since from there. */
    saved: (item: string, text: string) =>
      update(item, (now) => (!now || now.text === text ? null : { text: now.text, base: text })),
  };
}

export type TypedComments = ReturnType<typeof useTypedComments>;

/** A plan's text typed over *version* and not yet saved. */
export interface KeptEdit {
  readonly version: number;
  readonly text: string;
}

/** Where one person's unsaved edit of one round's plan is kept in this browser. */
function editSlot(userId: string, roundId: string): string {
  return `ge.plan-edit.v1:${encodeURIComponent(userId)}:${encodeURIComponent(roundId)}`;
}

/** The unsaved edit kept in this browser, or null when there is none or storage is off. */
function readEdit(userId: string, roundId: string): KeptEdit | null {
  try {
    const value: unknown = JSON.parse(window.localStorage.getItem(editSlot(userId, roundId)) ?? "null");
    if (typeof value !== "object" || value === null) return null;
    const { version, text } = value as Record<string, unknown>;
    return typeof version === "number" && typeof text === "string" ? { version, text } : null;
  } catch {
    return null;
  }
}

/** Keep *edit* in the browser; null removes it. */
function keepEdit(userId: string, roundId: string, edit: KeptEdit | null): void {
  const slot = editSlot(userId, roundId);
  try {
    if (edit) window.localStorage.setItem(slot, JSON.stringify(edit));
    else window.localStorage.removeItem(slot);
  } catch {
    // A full store must not keep older words, which a reload would give back as the newest.
    try {
      window.localStorage.removeItem(slot);
    } catch {
      // Storage is off altogether.
    }
  }
}

/** One person's unsaved edit of a round's plan, held by the page and kept in the browser until saved. */
export function useKeptEdit(userId: string, roundId: string) {
  const [edit, setEdit] = useState(() => readEdit(userId, roundId));
  /** Whether the kept copy is this page's own words or nothing: anything else was typed in another tab. */
  const ours = () => {
    const kept = readEdit(userId, roundId);
    return !kept || kept.text === edit?.text;
  };
  return {
    edit,
    /** Hold *next*, on the page and in the browser; null lets go of it. Only *typing* writes over another tab. */
    write: (next: KeptEdit | null, typing = false) => {
      if (typing || ours()) keepEdit(userId, roundId, next);
      setEdit(next);
    },
    /** Remove the copy kept in the browser; the page goes on showing the text. */
    forget: () => {
      if (ours()) keepEdit(userId, roundId, null);
    },
  };
}
