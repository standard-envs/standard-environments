import { cn } from "@/lib/utils";

/** The shared page-size options for public and private benchmark task lists. */
export const BENCHMARK_PAGE_SIZES = [50, 100, 200, 500] as const;

/** A labeled selector for benchmark task page sizes. */
export function PageSizeSelect({
  value,
  disabled = false,
  className,
  onChange,
}: {
  value: number;
  disabled?: boolean;
  className?: string;
  onChange: (value: number) => void;
}) {
  return (
    <label className={cn("inline-flex items-center gap-1.5 font-mono text-[11px] text-faint", className)}>
      per page
      <select
        className="input"
        value={value}
        disabled={disabled}
        onChange={(event) => onChange(Number(event.target.value))}
      >
        {BENCHMARK_PAGE_SIZES.map((size) => (
          <option key={size} value={size}>
            {size}
          </option>
        ))}
      </select>
    </label>
  );
}
