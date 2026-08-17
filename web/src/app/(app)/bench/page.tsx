import { RouteStub } from "@/components/route-stub";

export default function BenchPage() {
  return (
    <RouteStub
      href="/bench"
      title="Benchmark"
      spec="SPEC §8.3"
      summary="Suite composer, model × suite runner, and the public leaderboard. Suites are themselves bundles (task refs + commits), so a published result is reproducible. Trajectories are public; task content stays customer-visible only."
    />
  );
}
