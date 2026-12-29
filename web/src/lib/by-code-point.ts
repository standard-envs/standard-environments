/** Order two names by code point, as Python sorts them; JavaScript's own order puts an emoji before U+E000 to U+FFFF. */
export function byCodePoint(a: string, b: string): number {
  const x = [...a], y = [...b], at = x.findIndex((c, i) => c !== y[i]);
  return at < 0 ? x.length - y.length : x[at].codePointAt(0)! - (y[at]?.codePointAt(0) ?? -1);
}
