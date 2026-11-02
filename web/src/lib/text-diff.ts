/** One step of an edit script: keep `a[a]` as `b[b]`, drop `a[a]`, or add `b[b]`. */
export type DiffOp =
  | { kind: "equal"; a: number; b: number }
  | { kind: "delete"; a: number }
  | { kind: "insert"; b: number };

/** Myers' shortest edit script from *a* to *b*, one op per element, in order. */
export function diffSequence<T>(a: readonly T[], b: readonly T[]): DiffOp[] {
  // No cap (PR 1414 review): the trace grows with the square of the edits, so cost sits in one huge
  // block that keeps most of its words (rewritten blocks skip this) or a page of thousands of changed
  // blocks. Measured: 20,000 words with a third replaced, 570 ms; 4,000 blocks all rewritten, 343 ms;
  // the heaviest real candidate, about 330 ms. Bound this when a real page is measured slow.
  const n = a.length, m = b.length, offset = n + m + 1;
  const v = new Int32Array(2 * offset + 1);
  // Each step keeps only the diagonals it can read back, so memory grows with the edits.
  const trace: Int32Array[] = [];
  for (let d = 0; d <= n + m; d += 1) {
    trace.push(v.slice(offset - d - 1, offset + d + 2));
    for (let k = -d; k <= d; k += 2) {
      let x = k === -d || (k !== d && v[offset + k - 1] < v[offset + k + 1]) ? v[offset + k + 1] : v[offset + k - 1] + 1;
      let y = x - k;
      while (x < n && y < m && a[x] === b[y]) { x += 1; y += 1; }
      v[offset + k] = x;
      if (x >= n && y >= m) return backtrack(trace, n, m);
    }
  }
  return backtrack(trace, n, m);
}

/** Walk the saved diagonals from the end back to the start, emitting ops in order. */
function backtrack(trace: Int32Array[], n: number, m: number): DiffOp[] {
  const ops: DiffOp[] = [];
  let x = n, y = m;
  for (let d = trace.length - 1; d >= 0; d -= 1) {
    /** The furthest x saved for diagonal *k* before step *d*. */
    const at = (k: number) => trace[d][k + d + 1];
    const k = x - y;
    const previous = k === -d || (k !== d && at(k - 1) < at(k + 1)) ? k + 1 : k - 1;
    const px = at(previous), py = px - previous;
    while (x > px && y > py) { x -= 1; y -= 1; ops.push({ kind: "equal", a: x, b: y }); }
    if (d > 0) {
      if (x === px) { y -= 1; ops.push({ kind: "insert", b: y }); } else { x -= 1; ops.push({ kind: "delete", a: x }); }
    }
  }
  return ops.reverse();
}

// Unspaced scripts (Chinese, Japanese) make one token per run, so an edited paragraph shows struck
// whole, then new (PR 1414 review): readable, only coarse. The one real round so far is English.
/** Split text into word and whitespace tokens, so joining them gives the text back. */
export function tokens(text: string): string[] {
  return text.match(/\s+|[^\s]+/g) ?? [];
}
