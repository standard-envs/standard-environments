export type TaskOption = { id: string; title: string };

export type TaskQaProps = {
  inline?: boolean;
  benchmarkId?: string;
  taskIds?: string[];
  availableTasks?: TaskOption[];
  availableTasksPending?: boolean;
  availableTasksError?: string;
  onRetryAvailableTasks?: () => void;
  onOpen?: () => void;
};
