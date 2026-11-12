export type TaskOption = { id: string; title: string };

/** The chat plugin a conversation belongs to when it names none. */
export const TASK_QA_PLUGIN = "task-qa";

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
  /** An issue to start a refinement from; the workspace reports when it is done with it. */
  issueId?: string;
  onIssueLeft?: () => void;
  /** Why nothing new starts here: the caller has no pick of their own, or the switch keeps them out. */
  blocked?: "pick" | "closed";
};
