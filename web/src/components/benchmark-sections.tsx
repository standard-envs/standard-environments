import Link from "next/link";

import { BENCHMARK_TASK_SEARCH_PATH } from "@/lib/benchmark-views";
import { cn } from "@/lib/utils";

const SECTIONS = [
  { key: "library", href: "/benchmarks", label: "Library" },
  { key: "community", href: "/benchmarks/custom", label: "Community" },
] as const;

const NAV_SECTIONS = [...SECTIONS, { key: "tasks", href: BENCHMARK_TASK_SEARCH_PATH, label: "Tasks" }] as const;

/** Library, the published suites, or Community, the custom benchmarks an admin published. */
export type BenchmarkSection = (typeof SECTIONS)[number]["key"];

/** The box around a row of sections, here and on a workflow's page. */
export const SECTION_FRAME = "inline-flex rounded-md border border-border bg-panel p-0.5";

/** One section's look, picked or not; the page links and the in-place switch share it. */
export function sectionClass(picked: boolean) {
  return cn(
    "rounded px-3 py-1 font-mono text-[11.5px]",
    picked ? "bg-accent-dim text-accent" : "text-faint hover:bg-elev hover:text-muted",
  );
}

/** Keep shared filters when switching between Library and global Task Search. */
export function BenchmarkSections({ current, search = "" }: { current: (typeof NAV_SECTIONS)[number]["key"]; search?: string }) {
  const params = new URLSearchParams(search);
  params.delete("dataset_id");
  const query = params.size ? `?${params}` : "";
  return (
    <nav aria-label="Benchmark sections" className={SECTION_FRAME}>
      {NAV_SECTIONS.map(({ key, href, label }) => (
        <Link key={key} prefetch={query && key !== "community" ? false : undefined} href={key === "community" ? href : href + query} aria-current={current === key ? "page" : undefined} className={sectionClass(current === key)}>
          {label}
        </Link>
      ))}
    </nav>
  );
}

/** The same two sections switched in place, for a form that must not leave the page. */
export function BenchmarkSectionSwitch({
  current,
  onChange,
  disabled,
}: {
  current: BenchmarkSection;
  onChange: (section: BenchmarkSection) => void;
  disabled?: boolean;
}) {
  return (
    <div role="group" aria-label="Benchmark section" className={SECTION_FRAME}>
      {SECTIONS.map(({ key, label }) => (
        <button
          key={key}
          type="button"
          aria-pressed={current === key}
          disabled={disabled}
          className={sectionClass(current === key)}
          onClick={() => onChange(key)}
        >
          {label}
        </button>
      ))}
    </div>
  );
}
