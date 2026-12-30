import { formatViewerTime, formatViewerTimestamp } from "@/lib/utils";

/** What replaces Cancel once a run's stop was asked for: that it was, and when. */
export function CancelRequested({ at }: { at: string }) {
  return (
    <span className="font-mono text-[10.5px] text-warn">
      cancel requested{" "}
      <time dateTime={at} title={formatViewerTimestamp(at)} suppressHydrationWarning>{formatViewerTime(at)}</time>
    </span>
  );
}
