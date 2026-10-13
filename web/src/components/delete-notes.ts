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
  asked: { later: number; still_running: number },
  remaining: number,
  failed: number,
  meanwhile: string,
): string {
  const head = `${runs(remaining)} still to remove; ${meanwhile}. `;
  if (failed > 0) return `${head}${runs(failed)} failed to delete; Delete again to retry.`;
  if (asked.later > 0) return `${head}Delete again now for the next batch.`;
  if (asked.still_running > 0) return `${head}Delete again once they finish.`;
  return `${head}Some are held back by another user's run, a share, an analysis or a public score.`;
}
