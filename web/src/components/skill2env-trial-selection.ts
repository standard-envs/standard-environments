// Mirrors SharingRequest.selected_trial_ids max_length in services/api/src/ge_api/routers/skill2env.py.
export const MAX_SELECTED_TRIALS = 1000;

/** Keep selected trials enabled so they can be removed at the limit. */
export function canSelectTrial(ids: string[], id: string): boolean {
  return ids.includes(id) || ids.length < MAX_SELECTED_TRIALS;
}

/** Add or remove one selected trial while preserving the existing limit. */
export function toggleTrialSelection(ids: string[], id: string, checked: boolean): string[] {
  if (!checked) return ids.filter(/** Retain every other trial. */ (item) => item !== id);
  return canSelectTrial(ids, id) && !ids.includes(id) ? [...ids, id] : ids;
}
