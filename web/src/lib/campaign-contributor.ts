/** A contributor's hue on a board, from the ref that tells them apart, so it never needs a user id. */
export function contributorHue(ref: string): number {
  let hash = 0;
  for (const char of ref) hash = (hash * 31 + char.charCodeAt(0)) >>> 0;
  return hash % 360;
}

/** The colour a contributor's tiles, marks and swatches share on every viewer's board. */
export function contributorColor(ref: string): string {
  return `oklch(0.72 0.15 ${contributorHue(ref)})`;
}

/** Up to two initials from a display name, for a tile big enough to hold them, taken by whole character. */
export function contributorInitials(label: string | null): string {
  const words = (label ?? "").trim().split(/\s+/).filter(Boolean).map((word) => Array.from(word));
  const first = words[0];
  if (first === undefined) return "?";
  const last = words.length > 1 ? words[words.length - 1] : undefined;
  return (last === undefined ? first.slice(0, 2).join("") : `${first[0]}${last[0]}`).toUpperCase();
}
