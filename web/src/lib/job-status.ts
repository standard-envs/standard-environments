/** Terminal statuses shared by job polling and retained history. */
export const TERMINAL_JOB_STATUSES: ReadonlySet<string> = new Set([
  "succeeded", "failed", "cancelled",
]);
