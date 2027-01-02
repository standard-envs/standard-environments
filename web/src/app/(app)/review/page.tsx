import type { Metadata } from "next";

import { RouteStub } from "@/components/route-stub";

export const metadata: Metadata = { title: "Review queue" };

export default function ReviewPage() {
  return (
    <RouteStub
      href="/review"
      title="Review queue"
      summary="Throughput-optimized triage over the fixed pipeline: draft → validated → submitted → in_review → changes_requested → accepted | rejected. Gated on the can_review capability, which contributors earn through the benchmark's talent filter — the single choice that removes the entire subrole system."
    />
  );
}
