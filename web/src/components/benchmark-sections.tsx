import Link from "next/link";

import { cn } from "@/lib/utils";

const SECTIONS = [
  { key: "library", href: "/benchmarks", label: "Library" },
  { key: "community", href: "/benchmarks/custom", label: "Community" },
] as const;

/** Switches between the Library's published suites and Community Benchmarks, the
    custom benchmarks an admin published. */
export function BenchmarkSections({ current }: { current: (typeof SECTIONS)[number]["key"] }) {
  return (
    <nav aria-label="Benchmark sections" className="inline-flex rounded-md border border-border bg-panel p-0.5">
      {SECTIONS.map(({ key, href, label }) => (
        <Link
          key={key}
          href={href}
          aria-current={current === key ? "page" : undefined}
          className={cn(
            "rounded px-3 py-1 font-mono text-[11.5px]",
            current === key ? "bg-accent-dim text-accent" : "text-faint hover:bg-elev hover:text-muted",
          )}
        >
          {label}
        </Link>
      ))}
    </nav>
  );
}
