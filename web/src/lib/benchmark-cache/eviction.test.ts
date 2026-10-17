import { expect, it } from "vitest";
import { eviction } from "./eviction";
import { CACHE_BYTES } from "./protocol";

const metadata = [
  { key: "recent", bytes: 200_000_000, accessed: 3 },
  { key: "oldest", bytes: 200_000_000, accessed: 1 },
  { key: "middle", bytes: 100_000_000, accessed: 2 },
];

it("evicts oldest results at the 500 MB cap without counting a replaced value twice", () => {
  expect(eviction(metadata, "new", 250_000_000)).toEqual(["oldest", "middle"]);
  expect(eviction(metadata, "recent", 200_000_000)).toEqual([]);
  expect(eviction(metadata, "oldest", 250_000_000)).toEqual(["middle"]);
  expect(eviction(metadata, "oversized", CACHE_BYTES + 1)).toBeNull();
});

it("reserves origin quota for other data and declines results that cannot fit", () => {
  const small = [{ key: "old", bytes: 100, accessed: 1 }];
  expect(eviction(small, "new", 100, { quota: 1000, usage: 990 })).toEqual(["old"]);
  expect(eviction(small, "new", 109, { quota: 1000, usage: 990 })).toBeNull();
  expect(eviction([], "new", 1, { quota: 1000, usage: 1100 })).toBeNull();
});
