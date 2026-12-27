import { expect, it } from "vitest";

import CollectedRunPage from "../refinement-sessions/[workflowId]/runs/[runId]/page";
import WorkflowLanePage from "./[workflowId]/lanes/[lane]/page";
import RefinePage from "./[workflowId]/refine/page";
import EvalFormPage from "./[workflowId]/rounds/[roundId]/eval/page";
import PlanPage from "./[workflowId]/rounds/[roundId]/page";
import WorkflowRunPage from "./[workflowId]/runs/[runId]/page";
import WorkflowSettingsPage from "./[workflowId]/settings/page";

it.each([
  {
    workflowId: "abC00000-0000-4000-8000-000000000001",
    runId: "deF00000-0000-4000-8000-000000000002",
    workflow: "abc00000-0000-4000-8000-000000000001",
    run: "def00000-0000-4000-8000-000000000002",
  },
  { workflowId: "Named-Workflow", runId: "Named-Run", workflow: "Named-Workflow", run: "Named-Run" },
])("passes workflow and run IDs from $workflowId while preserving other route strings", async ({ workflowId, runId, workflow, run }) => {
  const lane = "Ops%2FMac";
  const roundId = "ABC00000-0000-4000-8000-000000000003";
  const session = "DEF00000-0000-4000-8000-000000000004";
  const runParams = { params: Promise.resolve({ workflowId, runId }), searchParams: Promise.resolve({ session }) };
  const roundParams = { params: Promise.resolve({ workflowId, roundId }) };
  const [lanePage, settings, refine, plan, evalForm, runPage, collected] = await Promise.all([
    WorkflowLanePage({ params: Promise.resolve({ workflowId, lane: encodeURIComponent(lane) }) }),
    WorkflowSettingsPage({ params: Promise.resolve({ workflowId }), searchParams: Promise.resolve({ lane }) }),
    RefinePage({ params: Promise.resolve({ workflowId }) }),
    PlanPage({ ...roundParams, searchParams: Promise.resolve({ from: "refinements" }) }),
    EvalFormPage(roundParams),
    WorkflowRunPage(runParams),
    CollectedRunPage(runParams),
  ]);
  expect(lanePage.props).toMatchObject({ workflowId: workflow, lane });
  expect(settings.props).toMatchObject({ workflowId: workflow, lane });
  expect(refine.props).toMatchObject({ workflowId: workflow, draftWorkflowId: workflowId });
  expect(plan.props).toMatchObject({ workflowId: workflow, roundId, fromRefinements: true });
  expect(evalForm.props).toMatchObject({ workflowId: workflow, roundId, draftWorkflowId: workflowId });
  expect(runPage.props).toMatchObject({ workflowId: workflow, runId: run, initialSessionId: session });
  expect(collected.props).toMatchObject({ workflowId: workflow, runId: run, initialSessionId: session, collected: true });
});
