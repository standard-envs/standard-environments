import { expect, it } from "vitest";
import { diffSequence, tokens, type DiffOp } from "./text-diff";

/** Rebuild *b* from *a* and an edit script, as a reader of the ops would. */
function apply<T>(a: T[], b: T[], ops: DiffOp[]): T[] {
  return ops.flatMap((op) => op.kind === "delete" ? [] : [op.kind === "equal" ? a[op.a] : b[op.b]]);
}

it.each([
  [[], []], [["a"], []], [[], ["a"]], [["a", "b", "c"], ["a", "b", "c"]],
  [["a", "b", "c", "a", "b", "b", "a"], ["c", "b", "a", "b", "a", "c"]],
  [["the", "cat", "sat"], ["the", "big", "cat", "sat", "down"]],
])("turns %j into %j with every element kept, dropped or added once", (a, b) => {
  const ops = diffSequence(a, b);
  expect(apply(a, b, ops)).toEqual(b);
  expect(ops.filter((op) => op.kind !== "insert").map((op) => (op as { a: number }).a)).toEqual(a.map((_, index) => index));
});

it("finds the shortest script: one insert for one added word", () => {
  const ops = diffSequence(["the", "cat", "sat"], ["the", "big", "cat", "sat"]);
  expect(ops.filter((op) => op.kind !== "equal")).toEqual([{ kind: "insert", b: 1 }]);
});

it("splits text into words and whitespace that join back to the text", () => {
  expect(tokens("  Hello,\n world ")).toEqual(["  ", "Hello,", "\n ", "world", " "]);
  expect(tokens("").join("")).toBe("");
});
