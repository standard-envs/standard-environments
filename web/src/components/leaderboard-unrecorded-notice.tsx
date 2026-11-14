import type { UnrecordedReason } from "@/lib/leaderboard-unrecorded";
import { cn } from "@/lib/utils";

/** One reason's sentence, with its trial count when it covers a run or group. */
function reasonLabel({ text, count }: UnrecordedReason): string {
  return count === undefined ? text : `${text} (${count} ${count === 1 ? "trial" : "trials"})`;
}

/** Say why scored trials are on no leaderboard, in the notice color; nothing when none are. */
export function LeaderboardUnrecordedNotice({
  reasons,
  className,
}: {
  reasons: readonly UnrecordedReason[];
  className?: string;
}) {
  if (reasons.length === 0) return null;
  return (
    <p
      role="status"
      aria-label="Not on the leaderboard"
      className={cn("whitespace-normal text-[11px] text-warn", className)}
    >
      Not on the leaderboard: {reasons.map(reasonLabel).join(" ")}
    </p>
  );
}
