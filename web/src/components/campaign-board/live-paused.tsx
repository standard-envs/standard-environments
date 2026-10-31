import { Button } from "@/components/ui/button";

/** Says the page is a stored view, with the one way to bring it up to date. */
export function LivePaused({ onRefresh, refreshing }: { onRefresh: () => void; refreshing: boolean }) {
  return (
    <p role="status" className="flex flex-wrap items-center gap-3 font-mono text-[11px] text-warn">
      Live updates are paused; this is the stored view.
      <Button type="button" variant="ghost" size="sm" disabled={refreshing} onClick={onRefresh}>
        Refresh
      </Button>
    </p>
  );
}
