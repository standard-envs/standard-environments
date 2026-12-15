"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";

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

/** Where a card control reads and writes: the page's store, the scope and board it may use, a count that moves with each new set
    of task and tool names drawn, and the card. */
interface Place { held: Held; scope: string | null; board: string | null; names: number; card: string | null }

const Choices = createContext<Place | null>(null);

/** Keep the board cards' controls while `scope` holds and nothing refuses it; any other scope, or a refusal, drops them. */
export function CardChoices({ scope, refused, children }: { scope: string; refused: boolean; children: ReactNode }) {
  const [held] = useState(() => new Held());
  const at = refused ? null : scope;
  useEffect(() => { if (held.scope !== at) held.reset(at, null); }, [held, at]);
  const place = useMemo(() => ({ held, scope: at, board: null, names: 0, card: null }), [held, at]);
  return <Choices.Provider value={place}>{children}</Choices.Provider>;
}

/** Tie the kept choices to the board `board` names, null while none is drawn, and count each new set of task and tool `names`
    it draws; another board, or a refusal, drops them. */
export function useHeldBoard(board: string | null, refused: boolean, names: string | null): Place | null {
  const page = useContext(Choices);
  const on = refused ? null : board;
  // A read still pending names nothing new; a refusal forgets the names with the board.
  const [drawn, setDrawn] = useState({ names, count: 0 });
  const now = refused ? null : names ?? drawn.names;
  const named = now === drawn.names ? drawn : { names: now, count: drawn.count + 1 };
  if (named !== drawn) setDrawn(named);
  useEffect(() => {
    const held = page?.held;
    if (held && held.board !== null && (refused || (board !== null && held.board !== board))) held.reset(held.scope, null);
  }, [page, board, refused]);
  return useMemo(() => page && { ...page, board: on, names: named.count }, [page, on, named.count]);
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

/** A control that can name a task or tool (a search, a picked task): never kept past its mount, and `initial` again in the first
    render on another scope, board or set of names, which may hide what it named. */
export function useCardInput<T>(initial: T): [T, (value: T) => void] {
  const place = useContext(Choices);
  return useAt(JSON.stringify([place?.scope ?? null, place?.board ?? null, place?.names ?? 0]), () => initial);
}
