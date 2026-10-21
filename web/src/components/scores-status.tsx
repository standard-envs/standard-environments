/** Say when stored scores are still being written, or when their last update failed. */
export function ScoresStatus({ updating, stale }: { readonly updating: boolean; readonly stale: boolean }) {
  if (stale) return <p role="status" className="text-warn">Scores may be stale: their last update failed.</p>;
  if (updating) return <p role="status" className="text-faint">Scores are still updating.</p>;
  return null;
}
