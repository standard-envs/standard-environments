/** Delay before reopening a stream the API refused: 2 s doubling to 30 s, up to 25% jitter. */
export function refusalDelay(refusals: number): number {
  return Math.min(2000 * 2 ** refusals, 30_000) * (1 + Math.random() / 4);
}

/** Whether a request answered with `status` is worth sending again: a timeout, a rate limit or a server error. */
export function retryableStatus(status: number): boolean {
  return status === 408 || status === 429 || status >= 500;
}
