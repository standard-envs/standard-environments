export type TaskOption = { id: string; title: string };

export type TaskQaProps = {
  benchmarkId?: string;
  taskIds?: string[];
  availableTasks?: TaskOption[];
  onOpen?: () => void;
};
