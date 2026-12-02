import { Button } from "@/components/ui/button";

/** Refresh a stored view, with a notice when live updates are paused. */
export function LivePaused({
  onRefresh, refreshing, showNotice = true,
}: { onRefresh: () => void; refreshing: boolean; showNotice?: boolean }) {
  const refresh = (
    <Button type="button" variant="ghost" size="sm" disabled={refreshing} onClick={onRefresh}>
      Refresh
    </Button>
  );
  if (!showNotice) return <div>{refresh}</div>;
  return (
    <p role="status" className="flex flex-wrap items-center gap-3 font-mono text-[11px] text-warn">
      Live updates are paused; this is the stored view.
      {refresh}
    </p>
  );
}
