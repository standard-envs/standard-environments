/** The key a launch's result is shown under, kept from its start; `settled` is the
 * reader's picks when it ended. */
export interface HeldLaunch {
  readonly key: string;
  readonly settled: string | null;
}

/** The launched selection's key from a launch's start until the reader's picks (*picksKey*)
 * move after it settles; launches still submit the live selection. */
export function heldLaunch(
  held: HeldLaunch | null,
  liveKey: string,
  picksKey: string,
  launching: boolean,
): HeldLaunch | null {
  if (launching) return held ?? { key: liveKey, settled: null };
  if (held === null) return null;
  if (held.settled === null) return { ...held, settled: picksKey };
  return held.settled === picksKey ? held : null;
}
