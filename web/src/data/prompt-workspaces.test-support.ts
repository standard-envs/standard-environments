/** Wire fixtures shaped like `routers/prompt_workspaces.py` responses. */

export const BENCHMARK = "5d0c1e2f-0000-4000-8000-00000000c0de";
export const TASK = "9788534d-ab4f-4f2a-9d58-e40f435f3c5f";
export const DRAFT = "60d190f2-5161-43d9-a99f-b838288e71ba";
export const REVISION = "7c2e4a91-3b5d-4f6e-8a1c-9d0b2e4f6a73";

/** The listing as `GET /custom-benchmarks/{id}/prompts` sends it. */
export function listingWire(overrides: Record<string, unknown> = {}) {
  return {
    picked: false,
    pull_request: null,
    benchmark_id: BENCHMARK,
    source_id: "1f0e2d3c-4b5a-4968-8776-655443322110",
    full_name: "davidbzyk/code_review_private",
    commit: "a".repeat(40),
    skills: [
      {
        folder: "review-orchestrator",
        path: "src/plugin/skills/review-orchestrator",
        files: [
          {
            path: "src/plugin/skills/review-orchestrator/SKILL.md",
            size: 120,
            edited: true,
            changed_upstream: false,
            digest: `sha256:${"c".repeat(64)}`,
          },
        ],
      },
    ],
    files: [
      { path: "src/review_core/launcher/prompt.md", size: 80, edited: false, changed_upstream: false, digest: null },
    ],
    roots: {
      skills: ["src/plugin/skills/review-orchestrator"],
      files: ["src/review_core/launcher/prompt.md"],
    },
    unlisted: [],
    tasks: [
      {
        task_id: TASK,
        name: "dev-contributor/ge-001",
        folder: "evals/tasks/ge-001",
        path: "evals/tasks/ge-001/instruction.md",
        instruction_paths: ["evals/tasks/ge-001/instruction.md"],
        edited: true,
        instruction_edited: true,
        draft_id: DRAFT,
        revision_id: REVISION,
        other_changes: ["tests/test.sh"],
      },
    ],
    view: { open_paths: [], selected_task_ids: [], saved: false },
    ...overrides,
  };
}

