/** The message a failed call carries, or *fallback*. */
export function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

/** "1 run" or "N runs". */
export function runs(count: number): string {
  return `${count} run${count === 1 ? "" : "s"}`;
}

/** What one delete round left behind, said so the next step is clear; *meanwhile*
    says what happens to the benchmark or draft until the last run goes. */
export function remainingNote(
  asked: { later: number; still_running: number; held_back: number },
  remaining: number,
  failed: number,
  meanwhile: string,
): string {
  const head = `${runs(remaining)} still to remove; ${meanwhile}. `;
  if (failed > 0) return `${head}${runs(failed)} failed to delete; Delete again to retry.`;
  // More left than the preview counted means runs started after it, which no reason explains.
  const started = remaining - (asked.later + asked.still_running + asked.held_back);
  if (started > 0)
    return `${head}${started === 1 ? "A run" : "Runs"} started after the preview; Delete again once ${started === 1 ? "it finishes" : "they finish"}.`;
  if (asked.later > 0) return `${head}Delete again now for the next batch.`;
  if (asked.still_running > 0) return `${head}Delete again once they finish.`;
  return `${head}Some are held back by another user's run, a share, an analysis or a public score.`;
}
