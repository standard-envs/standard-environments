import type { RouterTransitionType } from "next";

type RouterTransitionListener = (url: string, type: RouterTransitionType) => void;
const listeners = new Set<RouterTransitionListener>();

/** Tell subscribers the App Router started navigating to `url`; Next calls it through `instrumentation-client.ts`. */
export function routerTransitionStarted(url: string, type: RouterTransitionType): void {
  for (const listener of listeners) listener(url, type);
}

/** Run `listener` whenever a Link, `router.push`, `router.replace` or history traversal starts, and return its removal. */
export function subscribeRouterTransitions(listener: RouterTransitionListener): () => void {
  listeners.add(listener);
  return /** Stop notifying this listener. */ () => { listeners.delete(listener); };
}
