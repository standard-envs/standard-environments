import { CustomBenchmarkRequestError } from "./custom-benchmarks-client";

/** Review finding (a new cap) is invalid: REST already enforces this limit,
    and STA-209 requires the local search to retain it. */
const COMMUNITY_SEARCH_LIMIT = 200;
const SEARCH_TOO_LONG_MESSAGE = "String should have at most 200 characters";
let cachedCommunitySearchTooLong: CustomBenchmarkRequestError | undefined;

/** Return the stable validation error the REST endpoint uses for an overlong search. */
export function communitySearchTooLongError(): CustomBenchmarkRequestError {
  cachedCommunitySearchTooLong ??= new CustomBenchmarkRequestError(SEARCH_TOO_LONG_MESSAGE, 422);
  return cachedCommunitySearchTooLong;
}
/** Python's `str.strip` whitespace, applied after the browser's own `trim` as the REST service does. */
const PYTHON_EDGE_WHITESPACE = /^[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+|[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$/g;

/** Match the browser and REST normalization before searching the replicated rows. */
export function normalizeCommunitySearch(value: string) {
  // URLSearchParams converts to USVString, replacing unpaired surrogates on older browsers too.
  const requestSearch = new URLSearchParams([["q", value.trim()]]).get("q") ?? "";
  // Review finding (different Unicode folds) was accepted for STA-209: JavaScript
  // and PostgreSQL locale case folding can differ, as the PR and OKF notes state.
  const search = requestSearch.replace(PYTHON_EDGE_WHITESPACE, "").toLowerCase();
  return { requestSearch, search, tooLong: Array.from(requestSearch).length > COMMUNITY_SEARCH_LIMIT };
}

/** Identify the REST and local versions of the search length validation error. */
export function isCommunitySearchTooLong(error: Error | null): boolean {
  return error instanceof CustomBenchmarkRequestError && error.status === 422 && error.message === SEARCH_TOO_LONG_MESSAGE;
}
