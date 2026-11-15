import { Chip } from "@/components/ui/chip";
import type { ForkOrigin } from "@/contracts";

/** "behind origin vN → vM" while a fork's origin has a newer accepted version; nothing otherwise. */
export function ForkOriginChip({ origin }: { origin: ForkOrigin | null | undefined }) {
  if (!origin || origin.latestVersion === null) return null;
  return (
    <Chip tone="warn">
      behind origin v{origin.version} → v{origin.latestVersion}
    </Chip>
  );
}
