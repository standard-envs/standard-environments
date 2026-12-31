/** Explicit display titles keyed by lowercased `org/basename` where slug words differ. */
const PRODUCT_BENCHMARK_NAMES: Readonly<Record<string, string>> = {
  "gair/agencybench": "AgencyBench",
  "gair/lite": "AgencyBench",
  "terminal-bench-4/terminal-bench-4": "Terminal Bench 4.1",
};

/** The display name: explicit product titles first, else the slug's last segment as words. */
export function prettyBenchmarkName(benchmark: { readonly name: string; readonly org: string }): string {
  const { name } = benchmark;
  const basename = name.includes("/") ? name.slice(name.lastIndexOf("/") + 1) : name;
  const explicit = PRODUCT_BENCHMARK_NAMES[`${benchmark.org.toLowerCase()}/${basename.toLowerCase()}`];
  if (explicit) return explicit;
  const displaySlug =
    basename.toLowerCase() === "lite" && name.includes("/")
      ? `${benchmark.org}-${basename}`
      : basename;
  const words = displaySlug.split(/[-_]+/).filter(Boolean);
  if (words.length === 0) return basename;
  return words
    .map((word) =>
      word.toLowerCase() === "aa"
        ? "AA"
        : word[0]!.toUpperCase() + word.slice(1),
    )
    .join(" ");
}
