import type { Metadata } from "next";

import { CommunityIndex } from "./community-index";

export const metadata: Metadata = { title: "Community benchmarks" };

/** The Community Benchmarks page: published custom benchmarks open to every signed-in account. */
export default function CommunityBenchmarksPage() {
  return <CommunityIndex />;
}
