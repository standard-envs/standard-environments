/** The message a failed call carries, or *fallback*. */
export function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

/** "1 run" or "N runs". */
export function runs(count: number): string {
  return `${count} run${count === 1 ? "" : "s"}`;
}

/** What one delete round left behind, said so the next step is clear; *meanwhile* says what
    happens to the benchmark or draft until the last goes, *noun* what the count counts. */
export function remainingNote(
  asked: { later: number; still_running: number; held_back: number },
  remaining: number,
  failed: number,
  meanwhile: string,
  noun: readonly [string, string] = ["run", "runs"],
): string {
  const head = `${remaining} ${noun[remaining === 1 ? 0 : 1]} still to remove; ${meanwhile}. `;
  if (failed > 0) return `${head}${runs(failed)} failed to delete; Delete again to retry.`;
  // More left than the preview counted means runs started after it, which no reason explains.
  const started = remaining - (asked.later + asked.still_running + asked.held_back);
  if (started > 0)
    return started === 1
      ? `${head}A ${noun[0]} started after the preview; Delete again once it finishes.`
      : `${head}${noun[1][0].toUpperCase()}${noun[1].slice(1)} started after the preview; Delete again once they finish.`;
  if (asked.later > 0) return `${head}Delete again now for the next batch.`;
  if (asked.still_running > 0) return `${head}Delete again once they finish.`;
  return `${head}Some are held back by another user's run, a share, an analysis or a public score.`;
}
