import type { Metadata } from "next";

import { BenchmarksIndex } from "./benchmarks-index";

export const metadata: Metadata = { title: "Benchmarks" };

export default function BenchmarksPage() {
  return <BenchmarksIndex />;
}
