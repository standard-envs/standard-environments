import {isAlphanumeric, isSearchSeparator, pinnedLower, splitSearchWords} from './search-words.generated.ts';

export {isAlphanumeric, pinnedLower, splitSearchWords};

/** Axes written by zero_search_codec.py, in canonical query order. */
export const SEARCH_AXES = ['app', 'band', 'capability', 'difficulty', 'domain', 'mcp', 'runtime', 'shared', 'superseded'] as const;
export type SearchAxis = typeof SEARCH_AXES[number];

/** Whether *word* is one nonempty token from the Library splitter. */
export function isSearchWord(word: string): boolean {
  return word.length > 0 && !Array.from(word).some(isSearchSeparator);
}

/** *q* without the Library separators at either end, spelled as typed. */
export function trimSearchSeparators(q: string): string {
  const characters = Array.from(q);
  let start = 0;
  let end = characters.length;
  while (start < end && isSearchSeparator(characters[start])) start += 1;
  while (end > start && isSearchSeparator(characters[end - 1])) end -= 1;
  return characters.slice(start, end).join('');
}
