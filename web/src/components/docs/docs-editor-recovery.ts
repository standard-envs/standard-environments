import type { DocsDraft } from "@/data/docs-client";

interface DocsRecovery {
  draft: DocsDraft;
  baseRevisionId: string;
}

let identity: string | null = null;
const drafts = new Map<string, DocsRecovery>();

/** Keep recoverable drafts only for the currently authenticated identity. */
export function setDocsRecoveryIdentity(userId: string | null) {
  if (identity !== userId) { drafts.clear(); identity = userId; }
}

/** Drop all private editor recovery state on sign-out. */
export function clearDocsRecovery() { drafts.clear(); identity = null; }

/** Preserve a local snapshot immediately, including its optimistic-concurrency base. */
export function rememberDocsRecovery(userId: string, pageId: string, draft: DocsDraft, baseRevisionId: string) {
  if (identity === userId) drafts.set(pageId, structuredClone({ draft, baseRevisionId }));
}

/** Read a private recovery snapshot without sharing mutable state with the editor. */
export function readDocsRecovery(userId: string, pageId: string): DocsRecovery | undefined {
  const recovery = identity === userId ? drafts.get(pageId) : undefined;
  return recovery ? structuredClone(recovery) : undefined;
}

/** Remove saved or explicitly discarded local content from recovery. */
export function forgetDocsRecovery(userId: string, pageId: string) {
  if (identity === userId) drafts.delete(pageId);
}

/** Reconcile a completed save without clearing newer edits from a remounted editor. */
export function savedDocsRecovery(userId: string, pageId: string, submitted: DocsDraft, baseRevisionId: string, savedRevisionId: string) {
  const recovery = identity === userId ? drafts.get(pageId) : undefined;
  if (!recovery || recovery.baseRevisionId !== baseRevisionId) return;
  if (JSON.stringify(recovery.draft) === JSON.stringify(submitted)) drafts.delete(pageId);
  else recovery.baseRevisionId = savedRevisionId;
}
