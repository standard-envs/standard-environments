"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import type { Model } from "./board-model";

/** The display choices a mounted Analyze page keeps for one scope and board, so a board that remounts on them reopens them. */
class Held {
  scope: string | null = null;
  board: string | null = null;
  values = new Map<string, unknown>();

  /** Drop every kept value and keep later ones for this scope and board. */
  reset(scope: string | null, board: string | null) {
    this.scope = scope;
    this.board = board;
    this.values = new Map();
  }
}

/** Where a card control reads and writes: the page's store, the scope and board it may use, and the card. */
interface Place { held: Held; scope: string | null; board: string | null; card: string | null }

const Choices = createContext<Place | null>(null);

/** Keep the board cards' controls while `scope` holds and nothing refuses it; any other scope, or a refusal, drops them. */
export function CardChoices({ scope, refused, children }: { scope: string; refused: boolean; children: ReactNode }) {
  const [held] = useState(() => new Held());
  const at = refused ? null : scope;
  useEffect(() => { if (held.scope !== at) held.reset(at, null); }, [held, at]);
  const place = useMemo(() => ({ held, scope: at, board: null, card: null }), [held, at]);
  return <Choices.Provider value={place}>{children}</Choices.Provider>;
}

/** Tie the kept choices to the board `board` names, null while none is drawn; another board, or a refusal, drops them. */
export function useHeldBoard(board: string | null, refused: boolean): Place | null {
  const page = useContext(Choices);
  const on = refused ? null : board;
  useEffect(() => {
    const held = page?.held;
    if (held && held.board !== null && (refused || (board !== null && held.board !== board))) held.reset(held.scope, null);
  }, [page, board, refused]);
  return useMemo(() => page && { ...page, board: on }, [page, on]);
}

/** Hand the cards inside the place `useHeldBoard` gave. */
export function HeldChoices({ place, children }: { place: Place | null; children: ReactNode }) {
  return <Choices.Provider value={place}>{children}</Choices.Provider>;
}

/** Name the card whose controls the components inside read and write. */
export function ChoiceCard({ id, children }: { id: string; children: ReactNode }) {
  const board = useContext(Choices);
  const place = useMemo(() => board && { ...board, card: id }, [board, id]);
  return <Choices.Provider value={place}>{children}</Choices.Provider>;
}

/** A value `open` gives afresh in the first render where `at` differs, so no commit shows the old one beside it. */
function useAt<T>(at: string, open: () => T): [T, (value: T) => void] {
  const [state, setState] = useState(() => ({ at, value: open() }));
  const now = state.at === at ? state : { at, value: open() };
  if (now !== state) setState(now);
  /** Show `value` under the current `at`. */
  const set = useCallback((value: T) => setState({ at, value }), [at]);
  return [now.value, set];
}

/** A display choice (measure, view, scope, order, Show all, kind): the kept one when this card opens on a scope and board, else
    `initial`, looked up again in the first render on another scope or board. */
export function useCardChoice<T>(name: string, initial: T): [T, (value: T) => void] {
  const place = useContext(Choices);
  const key = place?.card != null ? `${place.card}:${name}` : null;
  const [value, set] = useAt(JSON.stringify([place?.scope ?? null, place?.board ?? null]), () => {
    const { held, scope, board } = place ?? {};
    // Review finding (STA-977 local review, the kept store read during render) does not hold: a value comes back only when
    // `held.scope` and `held.board` equal the place drawn now. A store over a kept row keeps its `board_id`, and a row
    // deleted and built again gets a new one (analyze_stats.py), so its choices reset as ADR-0052 decides.
    return key && held && scope && board && held.scope === scope && held.board === board && held.values.has(key) ? held.values.get(key) as T : initial;
  });
  /** Show `next` and keep it for this card's next mount under the same scope and board. */
  const choose = useCallback((next: T) => {
    set(next);
    if (!place || !key || !place.scope || !place.board) return;
    const { held, scope, board } = place;
    if (held.scope !== scope || held.board !== board) held.reset(scope, board);
    held.values.set(key, next);
  }, [place, key, set]);
  return [value, choose];
}

/** A control that can name one of `names` (a search, a picked task): never kept past its mount, and `initial` again in the first
    render on another scope or board, or where a name it last saw is gone; reordered or added names keep it. */
export function useCardInput<T>(initial: T, names: ReadonlySet<string>): [T, (value: T) => void] {
  const place = useContext(Choices);
  const at = JSON.stringify([place?.scope ?? null, place?.board ?? null]);
  const [state, setState] = useState({ at, names, value: initial });
  let now = state;
  // Review findings (STA-977 local review; PR 4034, a still-valid value cleared for a lost name it never matched) do not hold:
  // the input ruling resets on any lost entry, since a search or pick could have named it, and an addition alone keeps it.
  if (state.at !== at) now = { at, names, value: initial };
  else if (state.names !== names) now = { at, names, value: [...state.names].every((n) => names.has(n)) ? state.value : initial };
  if (now !== state) setState(now);
  /** Show `value` beside the names drawn now. */
  const set = useCallback((value: T) => setState((s) => ({ ...s, value })), []);
  return [now.value, set];
}

/** Each task of `m` as a search or pick names it, key, full and short name in one tuple, and each stored task row by its key
    alone, so a renamed or aliased task, or one whose row is gone though its names read the same, reads as gone. */
export function taskNames(m: Model): ReadonlySet<string> {
  return new Set([...m.tasks.map((t) => JSON.stringify([t, m.taskName(t), m.taskShort(t)])), ...m.d.tasks.map((t) => JSON.stringify([t.task]))]);
}
