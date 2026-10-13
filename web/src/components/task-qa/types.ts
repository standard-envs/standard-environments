export type TaskOption = { id: string; title: string };

export type TaskQaProps = {
  inline?: boolean;
  benchmarkId?: string;
  taskIds?: string[];
  availableTasks?: TaskOption[];
  onOpen?: () => void;
};
