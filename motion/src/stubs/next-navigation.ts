/** Ignore a navigation request: a video has no routes. */
function stay(..._args: unknown[]): void {}

/** A router whose every call does nothing. */
export function useRouter() {
  return { push: stay, replace: stay, prefetch: stay, back: stay, forward: stay, refresh: stay };
}

/** The path a rendered screen pretends to be on. */
export function usePathname(): string {
  return "/";
}

/** No query string in a video. */
export function useSearchParams(): URLSearchParams {
  return new URLSearchParams();
}
