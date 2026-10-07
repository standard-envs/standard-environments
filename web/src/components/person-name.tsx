import { Chip } from "@/components/ui/chip";
import type { PersonName as PersonNameData } from "@/data/person-names-client";
import { roleLabel } from "@/lib/identity";

/** Shown for an account whose user has saved no name; an account id is never shown instead. */
export const UNNAMED = "Unnamed";

/**
 * A person as every screen names them: the saved name or "Unnamed", then the role label.
 * `settled` is false while the names are loading or failed to load.
 */
export function PersonName({
  person,
  settled,
}: {
  person: PersonNameData | undefined;
  settled: boolean;
}) {
  if (!settled) return <span className="text-faint">—</span>;
  return (
    <span className="inline-flex flex-wrap items-center gap-1.5">
      <span className={person?.name ? undefined : "text-faint"}>{person?.name ?? UNNAMED}</span>
      {person ? <Chip>{roleLabel(person.role)}</Chip> : null}
    </span>
  );
}
