/** What the tab keeps of a workflow's refinement form, so typed text outlives leaving it. */
export interface RefinementDraft {
  /** One for each time the form is opened: the service takes the same one once. */
  readonly id: string;
  /** The picked run, by the lane and folder the service knows it by, and its name. */
  readonly run: { readonly lane: string; readonly folder: string; readonly name: string } | null;
  readonly wrong: string;
  readonly goal: string;
  readonly notes: string;
}

/** A form nobody has touched. */
export function untouched(): RefinementDraft {
  return { id: crypto.randomUUID(), run: null, wrong: "", goal: "", notes: "" };
}

/** Where the tab keeps one person's form for one workflow. */
function slot(userId: string, workflowId: string): string {
  return `ge.refinement-form.v1:${userId}:${workflowId}`;
}

/** Save *draft* in the tab, returning false when session storage refuses the write. */
export function storeDraft(userId: string, workflowId: string, draft: RefinementDraft): boolean {
  try {
    window.sessionStorage.setItem(slot(userId, workflowId), JSON.stringify(draft));
    return true;
  } catch {
    return false;
  }
}

/** Keep *draft* in the tab; with storage off the form holds it only while it is open. */
export function keepDraft(userId: string, workflowId: string, draft: RefinementDraft): RefinementDraft {
  storeDraft(userId, workflowId, draft);
  return draft;
}

/** What the tab kept of the form, or a form nobody has touched. */
export function restoreDraft(userId: string, workflowId: string): RefinementDraft {
  try {
    const saved = JSON.parse(window.sessionStorage.getItem(slot(userId, workflowId)) ?? "null") as Partial<RefinementDraft> | null;
    if (saved && typeof saved.id === "string") return { ...untouched(), ...saved };
  } catch {
    return untouched();
  }
  return keepDraft(userId, workflowId, untouched());
}
