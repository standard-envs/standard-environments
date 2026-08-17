import { RouteStub } from "@/components/route-stub";

export default function CatalogPage() {
  return (
    <RouteStub
      href="/catalog"
      title="Catalog"
      spec="SPEC §8.1"
      summary="The lab's buying surface: accepted bundles listed with price, license (exclusive / non_exclusive / benchmark_only), free sample tasks, and domain tags. Customer-visible, never public — which is why this route is capability-gated to lab and admin rather than living under a separate role tree."
    />
  );
}
