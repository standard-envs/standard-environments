const CHUNK_CHARACTERS = 100;
/** Python `str.split()` whitespace and NUL, which SQLite treats as the end of a pattern. */
const SEARCH_SEPARATOR = /[\x00\t-\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/;

/** Whether *word* is one nonempty token from the Library splitter. */
export function isSearchWord(word: string): boolean {
  return word.length > 0 && !SEARCH_SEPARATOR.test(word);
}

/** Split *q* into deduplicated lowercase chunks matching `catalog_search.split_words`. */
export function splitSearchWords(q: string): string[] {
  const words = new Set<string>();
  for (const rawWord of q.toLowerCase().split(SEARCH_SEPARATOR)) {
    const characters = Array.from(rawWord);
    for (let start = 0; start < characters.length; start += CHUNK_CHARACTERS) {
      words.add(characters.slice(start, start + CHUNK_CHARACTERS).join(''));
    }
  }
  return [...words];
}
