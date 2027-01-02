import type { Metadata } from "next";

import { TaskSearchIndex } from "./task-search-index";

export const metadata: Metadata = { title: "Task search" };

/** Search individual evaluation tasks across benchmarks. */
export default function TaskSearchPage() {
  return <TaskSearchIndex />;
}
