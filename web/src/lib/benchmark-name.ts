/** The display name: a qualified name's last segment as words, so "apex-agents/apex-agents"
 *  reads "Apex Agents"; AgencyBench keeps its product spelling for its `lite` edition. */
export function prettyBenchmarkName(benchmark: { readonly name: string; readonly org: string }): string {
  const { name } = benchmark;
  const basename = name.includes("/") ? name.slice(name.lastIndexOf("/") + 1) : name;
  if (
    benchmark.org.toLowerCase() === "gair" &&
    ["agencybench", "lite"].includes(basename.toLowerCase())
  ) {
    return "AgencyBench";
  }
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
