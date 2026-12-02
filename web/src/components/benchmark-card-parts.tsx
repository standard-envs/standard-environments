import { Chip, type ChipProps } from "@/components/ui/chip";

/** The columns of every benchmark card grid: one, two from `sm`, three from `lg`. */
export const BENCHMARK_CARD_GRID = "grid gap-3 sm:grid-cols-2 lg:grid-cols-3";

/** Chips a card shows before it folds the rest into "+N" (2026-12-02, STA-290: Dave asked for a capped tag row). */
const CARD_CHIP_LIMIT = 2;

/** One chip a card offers: its words and, when it is not a plain tag, its tone. */
export interface CardChip {
  readonly label: string;
  readonly tone?: ChipProps["tone"];
}

/** The first chips of a card, then a "+N" chip whose title names the others. */
export function CappedChips({ chips }: { chips: readonly CardChip[] }) {
  const hidden = chips.slice(CARD_CHIP_LIMIT);
  return (
    <>
      {chips.slice(0, CARD_CHIP_LIMIT).map((chip) => (
        <Chip key={chip.label} tone={chip.tone}>{chip.label}</Chip>
      ))}
      {hidden.length ? <Chip title={hidden.map((chip) => chip.label).join(", ")}>{`+${hidden.length}`}</Chip> : null}
    </>
  );
}
