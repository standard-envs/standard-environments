import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { EndpointModel, ModelEndpoint } from "@/contracts";

import { EmptyRun } from "./run-setup";
import { modelsFrom, pickerOf } from "@/data/roster.test-support";

const ENDPOINT_ID = "1a2b3c4d-0000-4000-8000-000000000001";
const JUDGE_ALIAS = "sh-1a2b3c4d-qwen-qwen3.8-27b";

function judgeModelRow(loaded: boolean): EndpointModel {
  return {
    modelId: "qwen/qwen3.8-27b",
    displayName: "Qwen 3.8 27B",
    gatewayAlias: JUDGE_ALIAS,
    harborModelName: `openai/${JUDGE_ALIAS}`,
    supportsTools: null,
    supportsVision: null,
    supportsReasoning: null,
    contextLength: 40553,
    loaded,
    modelFormat: "gguf",
    quantization: "UD-IQ1_M",
    declaredQuantization: null,
    quantizationSource: "probed",
    trainingContextLength: 262144,
    parameterCount: null,
    sizeBytes: null,
    parallelSlots: 4,
    speculativeDecoding: true,
    serverBuild: null,
    judgeCertified: true,
    seenAt: "2026-09-02T10:00:00Z",
    loadOptions: {
      nativeContextLength: 262144,
      contextLength: 40553,
      parallelSlots: 4,
      ggufVariant: "UD-IQ1_M",
      speculativeDecoding: true,
      serverBuild: null,
    },
  };
}

function endpoint(loaded: boolean): ModelEndpoint {
  return {
    id: ENDPOINT_ID,
    label: "workstation",
    access: "relay",
    hasUpstreamKey: true,
    anthropicDialect: true,
    status: "connected",
    createdAt: "2026-09-02T10:00:00Z",
    models: [judgeModelRow(loaded)],
  };
}

function renderEmptyRun(judgeModel: string, loaded: boolean) {
  return render(
    <EmptyRun
      picker={pickerOf([])}
      loadAgentModels={modelsFrom([])}
      agentsLoading={false}
      agentsError={null}
      target={null}
      onTargetChange={() => {}}
      onCredentialListingsChange={() => {}}
      devUserId="dev"
      credentials={[]}
      endpoints={[endpoint(loaded)]}
      sandboxProvider="gcpbatch"
      onPickSandbox={() => {}}
      sandboxDiskGb={undefined}
      onPickSandboxDiskGb={() => {}}
      lanes={[
        {
          provider: "gcpbatch",
          description: "GCP Batch",
          ready: true,
          reason: null,
          sizesBootDisk: false,
        },
      ]}
      lanesLoading={false}
      lanesError={null}
      judgeCredentialId=""
      onPickJudgeCredential={() => {}}
      judgeBackend=""
      onPickJudgeBackend={() => {}}
      judgeModel={judgeModel}
      onPickJudgeModel={() => {}}
      judgeEffort=""
      onPickJudgeEffort={() => {}}
      judgeChoices={[]}
      judgeSources={[]}
      onRun={() => {}}
      disabled={false}
    />,
  );
}

describe("EmptyRun judge load notice (430 review)", () => {
  it("offers to load an unloaded judge and labels the action accordingly", () => {
    renderEmptyRun(JUDGE_ALIAS, false);
    expect(screen.getByText(/Launching will load Qwen 3.8 27B on workstation/)).toBeTruthy();
    expect(screen.getByRole("button", { name: /Load and run/ })).toBeTruthy();
  });

  it("says Run when the judge is already loaded", () => {
    renderEmptyRun(JUDGE_ALIAS, true);
    expect(screen.getByRole("button", { name: /^▸ Run$/ })).toBeTruthy();
  });
});

describe("EmptyRun layout (487)", () => {
  it("EmptyRun is its own bounded scroll container", () => {
    const { container } = renderEmptyRun(JUDGE_ALIAS, true);
    const root = container.firstElementChild as HTMLElement;
    const classes = [...root.classList];
    expect(classes).toEqual(
      expect.arrayContaining(["min-h-0", "flex-1", "overflow-y-auto", "place-content-center-safe"]),
    );
    expect(classes).not.toContain("place-content-center");
  });
});

it("exposes focusable documentation targets for the actual run controls", /** Keep reveal bindings on the production setup fieldsets. */ () => {
  const view = renderEmptyRun(JUDGE_ALIAS, true);
  for (const key of ["run-agent", "run-grading", "run-execution"]) {
    expect(view.container.querySelector(`[data-docs-target="${key}"]`)).toHaveAttribute("tabindex", "-1");
  }
});
