import type { QaPlugin } from "./types";

/** The benchmark builder chat: its plugin and what its start page says. */
export const BUILDER: QaPlugin = {
  name: "benchmark-builder",
  title: "Benchmark builder",
  heading: "Say what you want to measure.",
  intro: "Describe the work you care about. The agent picks tasks from the public catalog and published Community benchmarks, shows you the list, and builds a private benchmark when you say go. It never starts a run.",
  placeholder: "What do you want to measure?",
};
