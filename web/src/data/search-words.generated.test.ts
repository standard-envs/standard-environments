import { expect, it } from "vitest";

import vectors from "./__fixtures__/search-words.json";
import { isSearchSeparator, pinnedLower, splitSearchWords } from "../../../services/zero/src/search-words.generated";

it.each(vectors)("$name", /** Match the ordered Python query pieces. */ ({ input, lower, words }) => {
  expect(splitSearchWords(input)).toEqual(words);
  expect(pinnedLower(input)).toBe(lower);
});

it("splits on Python whitespace and NUL", /** Check boundaries independently of lowercasing. */ () => {
  for (const separator of "\0\t\n\v\f\r\u001c\u001d\u001e\u001f \u0085\u00a0\u1680\u2000\u200a\u2028\u2029\u202f\u205f\u3000") {
    expect(isSearchSeparator(separator)).toBe(true);
  }
  for (const literal of ["", "!", "\u001b", "\u200b", "\ufeff", "😀"]) {
    expect(isSearchSeparator(literal)).toBe(false);
  }
});
