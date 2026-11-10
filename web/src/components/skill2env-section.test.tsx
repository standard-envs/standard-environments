import { QueryClient } from "@tanstack/react-query";
import {
  act,
  cleanup,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Credential } from "@/contracts";
import * as api from "@/data/client";
import * as benchmarkApi from "@/data/custom-benchmarks-client";
import * as skillApi from "@/data/skill2env-client";

import { emitChange, installFakeEventSource, LiveQueryProvider } from "@/lib/live-events.test-support";
import { Skill2EnvSection } from "./skill2env-section";
import { generationPage } from "./skill2env-feedback.test-support";

const source: skillApi.SkillSource = {
  source_id: "source-1",
  source_kind: "skillhub",
  source_url: "https://github.com/NVlabs/Skill2Env",
  source_revision: "immutable-revision",
  skill_path: "SkillHub/test_samples/game-developer",
  name: "Game developer",
  description: "Make games",
  license: "MIT",
  manifest_digest: "a".repeat(64),
  bundle_digest: "b".repeat(64),
  file_count: 4,
  size_bytes: 1024,
};
const credential: Credential = {
  id: "codex-credential",
  provider: "openai",
  kind: "oauth_subscription",
  label: "Personal Codex",
  fingerprint: "fingerprint",
  hint: "auth.json",
  credentialSource: "byo_oauth",
  health: "valid",
  usable: true,
  isDefault: true,
  createdAt: "2026-10-01T12:00:00Z",
};
const generation: skillApi.SkillGeneration = {
  generation_id: "generation-1",
  job_id: "job-1",
  status: "running",
  stage: "planning",
  source,
  options: {
    model: "gpt-5.6-sol",
    reasoning_effort: "xhigh",
    max_tasks_per_skill: null,
  },
  candidates: [],
  created_at: "2026-10-01T12:00:00Z",
  updated_at: "2026-10-01T12:00:00Z",
  error: null,
};

/** Gives each render an isolated owner query cache with retries disabled. */
function renderSection() {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
  return render(
    <LiveQueryProvider client={client}>
      
        <Skill2EnvSection userId="owner" canWrite />
      
    </LiveQueryProvider>,
  );
}

/** Sets ordinary production-shaped source, credential, model, and durable list responses. */
function defaultMocks() {
  vi.spyOn(skillApi, "fetchSkill2EnvConfig").mockResolvedValue({
    enabled: true,
    default_model: "gpt-5.6-sol",
    default_effort: "xhigh",
    max_upload_bytes: 32 * 1024 * 1024,
    reasoning_efforts: ["low", "medium", "high", "xhigh", "max"],
  });
  vi.spyOn(skillApi, "fetchSkillHub").mockResolvedValue({
    items: [
      {
        path: source.skill_path,
        name: source.name,
        description: source.description,
        license: source.license,
        source_url: source.source_url,
        source_revision: source.source_revision!,
      },
    ],
    total: 1,
  });
  vi.spyOn(skillApi, "fetchSkillGenerations").mockResolvedValue(generationPage([]));
  vi.spyOn(skillApi, "fetchSkillSharingRequests").mockResolvedValue([]);
  vi.spyOn(skillApi, "previewSkillSource").mockResolvedValue([source]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([credential]);
  vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([
    {
      id: "codex",
      state: "live",
      models: [{ slug: "gpt-5.6-sol", efforts: ["high", "xhigh"] }],
      label: "Codex",
      credentialProvider: "openai",
      credentialKinds: ["oauth_subscription", "api_key"],
      credentialRequired: true,
    },
  ]);
  vi.spyOn(benchmarkApi, "fetchCustomBenchmarks").mockResolvedValue([]);
}

beforeEach(() => {
  sessionStorage.clear();
  defaultMocks();
  installFakeEventSource();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("Skill2Env portfolio conversion", () => {
  it("waits for a refreshed login's model listing without reloading the form", async () => {
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValueOnce([
      { id: "codex", state: "unavailable", reason: "listing", models: [], label: "Codex", credentialProvider: "openai", credentialKinds: ["oauth_subscription", "api_key"], credentialRequired: true },
    ]);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderSection();
      await userEvent.click(screen.getByRole("button", { name: "Open Skill2Env" }));
      await userEvent.click(await screen.findByRole("button", { name: /Game developer/ }));
      await waitFor(() => expect(api.fetchJudgeCatalog).toHaveBeenCalledTimes(1));
      expect(screen.getByRole("button", { name: "Generate Harbor tasks" })).toBeDisabled();
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      expect(api.fetchJudgeCatalog).toHaveBeenCalledTimes(1);
      await act(async () => { emitChange(["listings:owner"]); await vi.advanceTimersByTimeAsync(1); });
      await waitFor(() => expect(screen.getByRole("button", { name: "Generate Harbor tasks" })).toBeEnabled());
      expect(screen.getByLabelText("Skill to convert")).toHaveValue(source.source_id);
      expect(api.fetchJudgeCatalog).toHaveBeenCalledTimes(2);
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      expect(api.fetchJudgeCatalog).toHaveBeenCalledTimes(2);
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  });

  it("uses server defaults and the server upload limit", async () => {
    vi.mocked(skillApi.fetchSkill2EnvConfig).mockResolvedValue({
      enabled: true,
      default_model: "gpt-5-custom",
      default_effort: "high",
      max_upload_bytes: 1024 * 1024,
      reasoning_efforts: ["high", "xhigh"],
    });
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([
      { id: "codex", state: "live", models: [{ slug: "gpt-5-custom", efforts: ["high"] }], label: "Codex", credentialProvider: "openai", credentialKinds: ["oauth_subscription", "api_key"], credentialRequired: true },
    ]);
    renderSection();
    await userEvent.click(screen.getByRole("button", { name: "Open Skill2Env" }));
    await waitFor(() => expect(screen.getByLabelText("Model")).toHaveValue("gpt-5-custom"));
    expect(screen.getByLabelText("Reasoning effort")).toHaveValue("high");
    await userEvent.selectOptions(screen.getByLabelText("Skill source"), "upload");
    const input = screen.getByLabelText("Skill ZIP (up to 1 MiB)");
    await userEvent.upload(input, new File([new Uint8Array(1024 * 1024 + 1)], "oversized.zip", { type: "application/zip" }));
    expect(screen.getByRole("button", { name: "Preview skill" })).toBeDisabled();
    expect(screen.getByRole("alert")).toHaveTextContent("ZIP files must be at most 1 MiB.");
    expect(skillApi.previewSkillSource).not.toHaveBeenCalled();
  });

  it("cannot reuse history while a source preview is pending", async () => {
    vi.mocked(skillApi.fetchSkillGenerations).mockResolvedValue(generationPage([
      { ...generation, status: "succeeded", stage: "complete" },
    ]));
    let resolvePreview!: (sources: skillApi.SkillSource[]) => void;
    vi.mocked(skillApi.previewSkillSource).mockImplementation(() => new Promise((resolve) => { resolvePreview = resolve; }));
    renderSection();
    await userEvent.click(screen.getByRole("button", { name: "Open Skill2Env" }));
    await screen.findByRole("button", { name: "Use this skill again" });
    await userEvent.click(await screen.findByRole("button", { name: /Game developer/ }));
    await waitFor(() => expect(skillApi.previewSkillSource).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: "Use this skill again" })).not.toBeInTheDocument();
    resolvePreview([source]);
    await screen.findByRole("button", { name: "Use this skill again" });
    expect(screen.getByLabelText("Skill to convert")).toHaveValue(source.source_id);
  });

  it("reuses a retained source snapshot without uploading it again", async () => {
    vi.mocked(skillApi.fetchSkillGenerations).mockResolvedValue(generationPage([
      { ...generation, status: "succeeded", stage: "complete" },
    ]));
    vi.spyOn(skillApi, "generateSkill").mockResolvedValue(generation);
    renderSection();
    await userEvent.click(screen.getByRole("button", { name: "Open Skill2Env" }));
    await userEvent.click(await screen.findByRole("button", { name: "Use this skill again" }));
    const submit = screen.getByRole("button", { name: "Generate Harbor tasks" });
    await waitFor(() => expect(submit).toBeEnabled());
    await userEvent.click(submit);
    await waitFor(() => expect(skillApi.generateSkill).toHaveBeenCalledWith(
      expect.objectContaining({ source_id: source.source_id, credential_id: credential.id }),
    ));
    expect(skillApi.previewSkillSource).not.toHaveBeenCalled();
  });
  it("offers only reasoning efforts accepted by the converter", async () => {
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([
      {
        id: "codex",
        label: "Codex",
        credentialProvider: "openai",
        credentialKinds: ["oauth_subscription", "api_key"],
        credentialRequired: true,
        state: "live",
        models: [{ slug: "gpt-5.6-sol", efforts: ["high", "xhigh", "ultra"] }],
      },
    ]);
    const user = userEvent.setup();
    renderSection();
    await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
    await screen.findByRole("option", { name: "high" });
    expect(screen.queryByRole("option", { name: "ultra" })).not.toBeInTheDocument();
  });

  it("opens from a tile and preserves inputs and active conversions when closed", async () => {
    vi.mocked(skillApi.fetchSkillGenerations).mockResolvedValue(generationPage([generation]));
    const cancel = vi
      .spyOn(skillApi, "cancelSkillGeneration")
      .mockResolvedValue();
    const user = userEvent.setup();
    renderSection();
    expect(
      screen.getByRole("button", { name: "Open Skill2Env" }),
    ).toHaveAttribute("aria-expanded", "false");
    expect(skillApi.fetchSkill2EnvConfig).not.toHaveBeenCalled();
    expect(skillApi.fetchSkillHub).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
    const search = await screen.findByPlaceholderText(
      "Skill name or source repository",
    );
    await user.type(search, "code-review");
    await user.click(screen.getByRole("button", { name: "Close Skill2Env" }));
    expect(search).not.toBeVisible();
    await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
    expect(search).toBeVisible();
    expect(search).toHaveValue("code-review");
    expect(await screen.findByText(/running.*planning/)).toBeVisible();
    expect(cancel).not.toHaveBeenCalled();
  });

  it("attributes NVIDIA and distinguishes hosted disablement from an empty portfolio", async () => {
    const user = userEvent.setup();
    vi.mocked(skillApi.fetchSkill2EnvConfig).mockResolvedValue({
      enabled: false,
      default_model: "gpt-5.6-sol",
      default_effort: "xhigh",
      max_upload_bytes: 32 * 1024 * 1024,
      reasoning_efforts: ["low", "medium", "high", "xhigh", "max"],
    });
    renderSection();
    await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
    expect(
      await screen.findByText(
        "Skill2Env conversion is not enabled on this deployment yet.",
      ),
    ).toBeVisible();
    expect(
      screen.getByRole("link", { name: "Skill2Env by NVIDIA Research" }),
    ).toHaveAttribute("href", "https://github.com/NVlabs/Skill2Env");
    expect(skillApi.fetchSkillGenerations).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("button", { name: "Generate Harbor tasks" }),
    ).not.toBeInTheDocument();
  });

  it("previews one source and submits the upstream defaults using only the chosen owner's credential", async () => {
    const submit = vi
      .spyOn(skillApi, "generateSkill")
      .mockResolvedValue(generation);
    const user = userEvent.setup();
    renderSection();
    await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
    await user.click(
      await screen.findByRole("button", { name: "Game developer" }),
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Generate Harbor tasks" }),
      ).toBeEnabled(),
    );
    await user.click(
      screen.getByRole("button", { name: "Generate Harbor tasks" }),
    );
    expect(submit).toHaveBeenCalledWith(
      expect.objectContaining({
        source_id: "source-1",
        credential_id: "codex-credential",
        model: "gpt-5.6-sol",
        reasoning_effort: "xhigh",
        max_tasks_per_skill: null,
        idempotency_key: expect.any(String),
      }),
    );
    expect(api.fetchJudgeCatalog).toHaveBeenCalledWith(
      expect.any(AbortSignal),
      "codex-credential",
    );
  });

  it("requires selecting one skill when an archive or repository has multiple skills", async () => {
    vi.mocked(skillApi.previewSkillSource).mockResolvedValue([
      source,
      { ...source, source_id: "source-2", name: "Other skill" },
    ]);
    const user = userEvent.setup();
    renderSection();
    await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
    await user.click(
      await screen.findByRole("button", { name: "Game developer" }),
    );
    expect(await screen.findByLabelText("Skill to convert")).toHaveValue("");
    expect(
      screen.getByRole("button", { name: "Generate Harbor tasks" }),
    ).toBeDisabled();
    await user.selectOptions(
      screen.getByLabelText("Skill to convert"),
      "source-2",
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Generate Harbor tasks" }),
      ).toBeEnabled(),
    );
  });

  it("shows disabled credentials and refuses unavailable defaults without substituting models", async () => {
    vi.mocked(api.fetchCredentials).mockResolvedValue([
      {
        ...credential,
        id: "expired",
        label: "Expired Codex",
        usable: false,
        health: "expired",
        unusableReason: "Credential expired",
      },
      credential,
    ]);
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([
      {
        id: "codex",
        state: "live",
        models: [{ slug: "other-model", efforts: ["high"] }],
        label: "Codex",
        credentialProvider: "openai",
        credentialKinds: ["oauth_subscription", "api_key"],
        credentialRequired: true,
      },
    ]);
    const user = userEvent.setup();
    renderSection();
    await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
    await user.click(
      await screen.findByRole("button", { name: "Game developer" }),
    );
    expect(
      await screen.findByText(
        "gpt-5.6-sol with xhigh is unavailable for this credential. Select an available model and effort to continue.",
      ),
    ).toBeVisible();
    expect(
      screen.getByRole("option", {
        name: "Expired Codex — Credential expired",
      }),
    ).toBeDisabled();
    expect(screen.getByLabelText("Model")).toHaveValue("gpt-5.6-sol");
    expect(
      screen.getByRole("button", { name: "Generate Harbor tasks" }),
    ).toBeDisabled();
  });

  it("reuses immutable intent after an uncertain submission and navigation, without cancelling", async () => {
    const submit = vi
      .spyOn(skillApi, "generateSkill")
      .mockRejectedValueOnce(new Error("Connection interrupted"))
      .mockResolvedValueOnce(generation);
    const cancel = vi
      .spyOn(skillApi, "cancelSkillGeneration")
      .mockResolvedValue();
    const user = userEvent.setup();
    const view = renderSection();
    await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
    await user.click(
      await screen.findByRole("button", { name: "Game developer" }),
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Generate Harbor tasks" }),
      ).toBeEnabled(),
    );
    await user.click(
      screen.getByRole("button", { name: "Generate Harbor tasks" }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "server may have accepted",
    );
    const first = submit.mock.calls[0][0];
    view.unmount();
    renderSection();
    await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
    await user.click(
      await screen.findByRole("button", {
        name: "Retry same generation request",
      }),
    );
    expect(submit.mock.calls[1][0]).toEqual(first);
    expect(cancel).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(sessionStorage.getItem("skill2env:owner")).toBeNull(),
    );
  });

  it("keeps retained candidates actionable beside skips and failures and shares no trials by default", async () => {
    vi.mocked(skillApi.fetchSkillGenerations).mockResolvedValue(generationPage([
      {
        ...generation,
        status: "succeeded",
        stage: "completed",
        candidates: [
          {
            variant: 0,
            task_name: "Accepted game",
            status: "retained",
            task_id: "task-1",
            task_digest: "c".repeat(64),
          },
          {
            variant: 1,
            task_name: "Skipped game",
            status: "skipped",
            reason: "No suitable workflow",
          },
          {
            variant: 2,
            task_name: "Failed game",
            status: "failed",
            reason: "Oracle did not pass",
          },
        ],
      },
    ]));
    const share = vi.spyOn(skillApi, "requestSkillSharing").mockResolvedValue({
      request_id: "request-1",
      task_id: "task-1",
      digest: "c".repeat(64),
      status: "pending",
      selected_trial_ids: [],
    });
    const withdraw = vi
      .spyOn(skillApi, "withdrawSkillSharing")
      .mockResolvedValue();
    const user = userEvent.setup();
    renderSection();
    await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
    expect(await screen.findByText("No suitable workflow")).toBeVisible();
    expect(screen.getByText("Oracle did not pass")).toBeVisible();
    const candidate = screen.getByText("Accepted game").closest("li")!;
    expect(
      within(candidate).getByRole("link", { name: "Run standalone" }),
    ).toHaveAttribute("href", "/tasks/task-1");
    await user.click(
      within(candidate).getByRole("button", { name: "Request sharing" }),
    );
    expect(
      within(candidate).getByRole("checkbox", {
        name: "Include selected completed trials",
      }),
    ).not.toBeChecked();
    await user.click(
      within(candidate).getByRole("button", { name: "Submit sharing request" }),
    );
    expect(share).toHaveBeenCalledWith("task-1", []);
    expect(
      await screen.findByRole("button", { name: "Withdraw sharing request" }),
    ).toBeVisible();
    expect(
      await screen.findByText(
        "Sharing requested. This task remains private pending review.",
      ),
    ).toBeVisible();
    await user.click(
      screen.getByRole("button", { name: "Withdraw sharing request" }),
    );
    expect(withdraw).toHaveBeenCalledWith("request-1");
    expect(
      await screen.findByText(
        "Sharing request withdrawn. The task and its trials remain private.",
      ),
    ).toBeVisible();
    expect(
      within(candidate).getByRole("link", { name: "Open task" }),
    ).toBeVisible();
  });
});
