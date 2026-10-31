export type TaskOption = { id: string; title: string };

/** A conversational plugin other than Task QA, and what its start page says. */
export type QaPlugin = { name: string; title: string; heading: string; intro: string; placeholder: string };

export type TaskQaProps = {
  inline?: boolean;
  plugin?: QaPlugin;
  benchmarkId?: string;
  taskIds?: string[];
  availableTasks?: TaskOption[];
  availableTasksPending?: boolean;
  availableTasksError?: string;
  onRetryAvailableTasks?: () => void;
  onOpen?: () => void;
};
