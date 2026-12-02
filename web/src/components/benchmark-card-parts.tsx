import { Chip, type ChipProps } from "@/components/ui/chip";

/** The columns of every benchmark card grid: one, two from `sm`, three from `lg`. */
export const BENCHMARK_CARD_GRID = "grid gap-3 sm:grid-cols-2 lg:grid-cols-3";

/** Chips a card shows before "+N" names the rest: STA-290 (2026-12-02) asked for compact cards three across. */
const CARD_CHIP_LIMIT = 2;

/** One chip a card offers: its words and, when it is not a plain tag, its tone. */
export interface CardChip {
  readonly label: string;
  readonly tone?: ChipProps["tone"];
}

/** The first chips of a card, each truncating to its row with its whole label as a title,
 * then a "+N" chip whose title names the others. */
export function CappedChips({ chips }: { chips: readonly CardChip[] }) {
  const hidden = chips.slice(CARD_CHIP_LIMIT);
  const names = hidden.map((chip) => chip.label).join(", ");
  return (
    <>
      {/* Keys are labels: a benchmark's keys are deduped by `_axis_keys` and the registry's term labels are unique. */}
      {chips.slice(0, CARD_CHIP_LIMIT).map((chip) => (
        <Chip key={chip.label} tone={chip.tone} className="min-w-0 max-w-full" title={chip.label}>
          <span className="truncate">{chip.label}</span>
        </Chip>
      ))}
      {hidden.length ? (
        <Chip title={names}>{`+${hidden.length}`}<span className="sr-only">{` more: ${names}`}</span></Chip>
      ) : null}
    </>
  );
}
