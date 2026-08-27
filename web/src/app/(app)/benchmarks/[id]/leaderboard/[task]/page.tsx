import { TaskLeaderboard } from "./task-leaderboard";

export default async function TaskLeaderboardPage({
  params,
}: {
  params: Promise<{ id: string; task: string }>;
}) {
  const { id, task } = await params;
  return <TaskLeaderboard datasetId={id} taskName={decodeURIComponent(task)} />;
}
