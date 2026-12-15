"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";

/** The card controls a mounted Analyze page keeps for one scope and board, so a board that remounts on them reopens them. */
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

/** Tie the kept controls to the board `board` names, null while none is drawn; another board, or a refusal, drops them. */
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

/** A card control's value: the kept one when this card reopens on the same scope and board, else `initial`. */
export function useCardChoice<T>(name: string, initial: T): [T, (value: T) => void] {
  const place = useContext(Choices);
  const key = place?.card != null ? `${place.card}:${name}` : null;
  const [value, setValue] = useState<T>(() => {
    const { held, scope, board } = place ?? {};
    return key && held && scope && board && held.scope === scope && held.board === board && held.values.has(key) ? held.values.get(key) as T : initial;
  });
  /** Show `next` and keep it for this card's next mount under the same scope and board. */
  const choose = useCallback((next: T) => {
    setValue(next);
    if (!place || !key || !place.scope || !place.board) return;
    const { held, scope, board } = place;
    if (held.scope !== scope || held.board !== board) held.reset(scope, board);
    held.values.set(key, next);
  }, [place, key]);
  return [value, choose];
}
