import { QueryClient } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as fixtures from "./fixtures";
import { trialDetail } from "./trial.test-support";
import * as api from "./client";
import * as streamApi from "./trial-stream";
import { installFakeEventSource, LiveQueryProvider } from "@/lib/live-events.test-support";
import { transcriptFromAtif, useLiveTranscript, useWorkspace, type NavigationIntents } from "./hooks";

/** A fresh query client inside the live-events provider, as `hooks.test.tsx` builds it. */
function wrapper({ gcTime = 0 }: { gcTime?: number } = {}) {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime, staleTime: 0 },
      mutations: { retry: false },
    },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <LiveQueryProvider client={client}>
      {children}
    </LiveQueryProvider>
  );
  return { client, Wrapper };
}

const intents: NavigationIntents = {
  openTrial: vi.fn(),
  openCriterion: vi.fn(),
};

beforeEach(() => {
  window.localStorage.clear();
  installFakeEventSource();
});
afterEach(() => vi.unstubAllGlobals());

describe("thinking tokens in transcript projection and merges", () => {
  it("populates step and total thinking tokens and leaves unreported thinking null", () => {
    const withThinking = transcriptFromAtif(
      "t-thinking",
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "claude-code", model_name: "claude-sonnet-5" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            reasoning_content: "Plan the edit.",
            message: "Editing file.",
            metrics: {
              prompt_tokens: 300,
              completion_tokens: 80,
              extra: { output_tokens_details: { thinking_tokens: 43 } },
            },
          },
          {
            step_id: 2,
            source: "agent",
            message: "Done.",
            metrics: {
              prompt_tokens: 400,
              completion_tokens: 20,
              extra: { output_tokens_details: { thinking_tokens: 17 } },
            },
          },
        ],
      },
      "complete",
    );
    expect(withThinking.tokens.thinking).toBe(60);
    const stepOneMessage = withThinking.steps.find((s) => s.id === "1:message");
    expect(stepOneMessage?.tokens).toEqual({ input: 300, output: 80, thinking: 43 });

    const withoutThinking = transcriptFromAtif(
      "t-plain",
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "claude-code", model_name: "claude-sonnet-5" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            message: "Plain answer.",
            tool_calls: [{ tool_call_id: "c1", function_name: "ls", arguments: {} }],
            metrics: { prompt_tokens: 100, completion_tokens: 20 },
          },
        ],
      },
      "complete",
    );
    expect(withoutThinking.tokens.thinking).toBeNull();
    expect(withoutThinking.steps[0]?.tokens).toEqual({ input: 100, output: 20 });
    expect(withoutThinking.steps[0]?.tokens?.thinking).toBeUndefined();
  });

  it("preserves thinking tokens when retainedMetrics replaces tokens on terminal playback", async () => {
    const trialId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
    vi.spyOn(api, "fetchApiTrial").mockResolvedValue(
      trialDetail(trialId, { finished_at: null, n_reasoning_tokens: null }),
    );
    const retainedMetrics = {
      total_trajectories: 1,
      observed_trajectories: 1,
      known_prompt_tokens: 600,
      prompt_tokens_covered_trajectories: 1,
      known_cached_tokens: null,
      cached_tokens_covered_trajectories: 0,
      known_completion_tokens: 60,
      completion_tokens_covered_trajectories: 1,
      known_cost_usd: null,
      cost_usd_covered_trajectories: 0,
      estimated_cost_usd: 0.5,
      estimated_trajectories: 1,
      pricing_basis: "Frozen catalog token rates",
    };
    vi.spyOn(api, "fetchTranscript").mockResolvedValue({
      ...fixtures.transcript,
      trialId,
      status: "running",
      costUsd: null,
      retainedMetrics,
      tokens: { input: 600, cache: null, output: 60, thinking: null },
    });
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({
        type: "complete",
        data: {
          state: "complete",
          trial_id: trialId,
          trajectory: {
            schema_version: "ATIF-v1.7",
            agent: { name: "codex" },
            final_metrics: { extra: { reasoning_output_tokens: 215 } },
            steps: [{ step_id: 1, source: "agent", message: "recorded playback" }],
          },
        },
      });
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useWorkspace(fixtures.TASK_ID, trialId, intents, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await waitFor(() =>
      expect(mounted.result.current.resources.transcript?.tokens.thinking).toBe(215),
    );
  });

  it.each([
    ["complete", false],
    ["error", false],
    ["complete", true],
  ] as const)(
    "keeps a finished %s trial header thinking count unknown during mid-replay (retainedMetrics=%s)",
    async (recordedStatus, withRetainedMetrics) => {
      const trialId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
      vi.spyOn(api, "fetchApiTrial").mockResolvedValue(
        trialDetail(trialId, { finished_at: null, n_reasoning_tokens: null }),
      );
      vi.spyOn(api, "fetchTranscript").mockResolvedValue({
        ...fixtures.transcript,
        trialId,
        status: recordedStatus,
        costUsd: 0.42,
        retainedMetrics: withRetainedMetrics
          ? {
              total_trajectories: 1,
              observed_trajectories: 1,
              known_prompt_tokens: 300,
              prompt_tokens_covered_trajectories: 1,
              known_cached_tokens: null,
              cached_tokens_covered_trajectories: 0,
              known_completion_tokens: 80,
              completion_tokens_covered_trajectories: 1,
              known_cost_usd: 0.42,
              cost_usd_covered_trajectories: 1,
              estimated_cost_usd: null,
              estimated_trajectories: 0,
              pricing_basis: null,
            }
          : null,
        tokens: { input: 300, cache: null, output: 80, thinking: null },
      });
      vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
        await onEvent({
          type: "state",
          data: {
            stream_ref: `${trialId}:t`,
            trial_name: "t",
            agent_name: "claude-code",
            state: "running",
            last_step_id: 1,
            estimated_cost_usd: 0.1,
            live_tier: "incremental",
          },
        });
        await onEvent({
          type: "step",
          id: 1,
          data: {
            step_id: 1,
            source: "agent",
            message: "first replayed turn",
            tool_calls: [{ tool_call_id: "c1", function_name: "Bash", arguments: {} }],
            metrics: {
              prompt_tokens: 300,
              completion_tokens: 80,
              extra: { output_tokens_details: { thinking_tokens: 43 } },
            },
          },
        });
        await new Promise(() => {});
      });
      const { Wrapper } = wrapper();
      const mounted = renderHook(
        () => useWorkspace(fixtures.TASK_ID, trialId, intents, "dev-contributor"),
        { wrapper: Wrapper },
      );

      await waitFor(() => {
        const current = mounted.result.current.resources.transcript;
        expect(current?.status).toBe(recordedStatus);
        expect(current?.steps.some((s) => s.id === "1:message")).toBe(true);
      });
      const current = mounted.result.current.resources.transcript!;
      expect(current.tokens.thinking).toBeNull();
      expect(current.steps.find((s) => s.id === "1:message")?.tokens).toEqual({
        input: 300,
        output: 80,
        thinking: 43,
      });
    },
  );

  it("keeps a running trial's header thinking count unknown while its live turns arrive", async () => {
    const trialId = "5b0c7e1a-2f43-4d8e-9a61-0c3f5e7d2b19";
    vi.spyOn(api, "fetchApiTrial").mockResolvedValue(
      trialDetail(trialId, { finished_at: null, n_reasoning_tokens: null }),
    );
    vi.spyOn(api, "fetchTranscript").mockResolvedValue({
      ...fixtures.transcript,
      trialId,
      status: "running",
      costUsd: null,
      retainedMetrics: null,
      tokens: { input: null, cache: null, output: null, thinking: null },
    });
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({
        type: "state",
        data: {
          stream_ref: `${trialId}:t`,
          trial_name: "t",
          agent_name: "claude-code",
          state: "running",
          last_step_id: 1,
          estimated_cost_usd: 0.1,
          live_tier: "incremental",
        },
      });
      await onEvent({
        type: "step",
        id: 1,
        data: {
          step_id: 1,
          source: "agent",
          message: "first live turn",
          tool_calls: [{ tool_call_id: "c1", function_name: "Bash", arguments: {} }],
          metrics: {
            prompt_tokens: 300,
            completion_tokens: 80,
            extra: { output_tokens_details: { thinking_tokens: 43 } },
          },
        },
      });
      await new Promise(() => {});
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useWorkspace(fixtures.TASK_ID, trialId, intents, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() => {
      const current = mounted.result.current.resources.transcript;
      expect(current?.status).toBe("running");
      expect(current?.steps.some((s) => s.id === "1:message")).toBe(true);
    });
    const current = mounted.result.current.resources.transcript!;
    expect(current.tokens.thinking).toBeNull();
    expect(current.steps.find((s) => s.id === "1:message")?.tokens?.thinking).toBe(43);
  });

  it("preserves a valid recorded thinking total during mid-replay while keeping the turn count", async () => {
    const trialId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
    vi.spyOn(api, "fetchApiTrial").mockResolvedValue(
      trialDetail(trialId, { finished_at: null, n_reasoning_tokens: 160 }),
    );
    vi.spyOn(api, "fetchTranscript").mockResolvedValue({
      ...fixtures.transcript,
      trialId,
      status: "complete",
      tokens: { input: 62930, cache: 58000, output: 363, thinking: 160 },
    });
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({
        type: "state",
        data: {
          stream_ref: `${trialId}:t`,
          trial_name: "t",
          agent_name: "claude-code",
          state: "running",
          last_step_id: 1,
          live_tier: "incremental",
        },
      });
      await onEvent({
        type: "step",
        id: 1,
        data: {
          step_id: 1,
          source: "agent",
          message: "first replayed turn",
          tool_calls: [{ tool_call_id: "c1", function_name: "Bash", arguments: {} }],
          metrics: {
            prompt_tokens: 300,
            completion_tokens: 80,
            extra: { output_tokens_details: { thinking_tokens: 43 } },
          },
        },
      });
      await new Promise(() => {});
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useWorkspace(fixtures.TASK_ID, trialId, intents, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(
        mounted.result.current.resources.transcript?.steps.some((s) => s.id === "1:message"),
      ).toBe(true),
    );
    const current = mounted.result.current.resources.transcript!;
    expect(current.status).toBe("complete");
    expect(current.tokens.thinking).toBe(160);
    expect(current.steps.find((s) => s.id === "1:message")?.tokens?.thinking).toBe(43);
  });

  it.each(["complete", "failed"] as const)(
    "keeps header thinking count unknown on a %s terminal notice generated from a preview",
    async (terminalType) => {
      const trialId = "7db115b0-5575-4d8a-a6f1-dd2481988ceb:trial-1";
      vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
        await onEvent({
          type: "state",
          data: {
            stream_ref: trialId,
            trial_name: "trial-1",
            agent_name: "claude-code",
            state: "running",
            last_step_id: 1,
            live_tier: "incremental",
          },
        });
        await onEvent({
          type: "step",
          id: 1,
          data: {
            step_id: 1,
            source: "agent",
            message: "partial preview turn",
            tool_calls: [{ tool_call_id: "c1", function_name: "Bash", arguments: {} }],
            metrics: {
              prompt_tokens: 300,
              completion_tokens: 80,
              extra: { output_tokens_details: { thinking_tokens: 43 } },
            },
          },
        });
        if (terminalType === "complete") {
          await onEvent({
            type: "complete",
            data: { state: "complete", trial_id: null, trajectory: null },
          });
        } else {
          await onEvent({ type: "failed", data: { state: "failed", detail: "boom" } });
        }
      });
      const { Wrapper } = wrapper();
      const mounted = renderHook(
        () => useLiveTranscript(trialId, "dev-contributor", true),
        { wrapper: Wrapper },
      );

      await waitFor(() =>
        expect(mounted.result.current.transcript?.status).toBe(
          terminalType === "complete" ? "complete" : "error",
        ),
      );
      const current = mounted.result.current.transcript!;
      expect(current.tokens.thinking).toBeNull();
      expect(current.steps.find((s) => s.id === "1:message")?.tokens?.thinking).toBe(43);
    },
  );

  it("keeps recorded thinking count when a terminal live-reference stream has no thinking count and retainedMetrics is null", async () => {
    const reference = "0f5d7f5e-2d2b-4a8e-9d7c-6c1f4b3a2e10:or_clarify_032__Ab3dE";
    const trialId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
    vi.spyOn(api, "fetchApiTrial").mockResolvedValue(
      trialDetail(trialId, { n_reasoning_tokens: 160 }),
    );
    let ingest!: () => void;
    const fetchTranscript = vi.spyOn(api, "fetchTranscript").mockReturnValue(
      new Promise((resolve) => {
        ingest = () =>
          resolve({
            ...fixtures.transcript,
            trialId,
            status: "complete",
            costUsd: 0.99,
            retainedMetrics: null,
            tokens: { input: 500, cache: null, output: 70, thinking: 160 },
            agentVersion: "2.1.280",
            reportedAgentVersion: "2.1.280",
            agentVersionCheck: "match",
          });
      }),
    );
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({
        type: "complete",
        data: {
          state: "complete",
          trial_id: trialId,
          trajectory: {
            schema_version: "ATIF-v1.7",
            agent: { name: "claude-code", model_name: "claude-sonnet-5" },
            steps: [{ step_id: 1, source: "agent", message: "streamed-final" }],
            final_metrics: {
              total_prompt_tokens: 900,
              total_completion_tokens: 120,
              total_cost_usd: 0.25,
            },
          },
        },
      });
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useWorkspace(fixtures.TASK_ID, reference, intents, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(fetchTranscript).toHaveBeenCalled());
    await waitFor(() => expect(mounted.result.current.isLoading).toBe(false));
    await act(async () => ingest());
    await waitFor(() =>
      expect(mounted.result.current.resources.transcript?.agentVersion).toBe("2.1.280"),
    );
    const current = mounted.result.current.resources.transcript!;
    expect(current.tokens.thinking).toBe(160);
    expect(current.tokens.input).toBe(900);
    expect(current.tokens.output).toBe(120);
    expect(current.costUsd).toBe(0.25);
    expect(current.steps.some((s) => s.detail === "streamed-final")).toBe(true);
  });

  it("omits missing input and output subtotals on thinking-only steps instead of fabricating zero", () => {
    const projected = transcriptFromAtif(
      "trial-thinking-only",
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "claude-code" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            message: "only thinking count reported",
            tool_calls: [{ tool_call_id: "c1", function_name: "Bash", arguments: {} }],
            metrics: { extra: { reasoning_tokens: 43 } },
          },
        ],
      },
      "complete",
    );
    expect(projected.tokens.thinking).toBe(43);
    expect(projected.steps[0]?.tokens).toEqual({ thinking: 43 });
  });

  it.each([
    ["1 of 2 read", { total_trajectories: 2, observed_trajectories: 1 }, null],
    ["2 of 2 read", { total_trajectories: 2, observed_trajectories: 2 }, 43],
    ["2 of 2 read, inventory unknown", { total_trajectories: 2, observed_trajectories: 2, missing_trajectory_inventory: true }, null],
  ])("shows a combined playback's step sum only when every trajectory was read (%s)", (_label, retained, expected) => {
    const projected = transcriptFromAtif(
      "t-combined",
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "claude-code", model_name: "claude-sonnet-5" },
        extra: { _ge_retained_metrics: retained },
        steps: [
          {
            step_id: 1,
            source: "agent",
            message: "read source",
            tool_calls: [{ tool_call_id: "c1", function_name: "Bash", arguments: {} }],
            metrics: { prompt_tokens: 300, completion_tokens: 80, extra: { output_tokens_details: { thinking_tokens: 43 } } },
          },
        ],
      },
      "complete",
      undefined,
      { sourceComplete: true },
    );
    expect(projected.tokens.thinking).toBe(expected);
    expect(projected.steps[0]?.tokens).toEqual({ input: 300, output: 80, thinking: 43 });
  });
});
