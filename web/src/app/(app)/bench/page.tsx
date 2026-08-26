import { redirect } from "next/navigation";

/**
 * `/bench` folded into `/benchmarks/[id]` (principal ruling, 2026-08-26).
 *
 * A redirect rather than a deleted route: the page was linked from the nav
 * and from anything anyone bookmarked, and sending those to the benchmark
 * list is friendlier than a 404. `/bench/[trial]` is untouched — the trial
 * record is still addressed there, and the Results tab still links to it.
 */
export default function BenchPage() {
  redirect("/benchmarks");
}
