import { act, cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as skillApi from "@/data/skill2env-client";
import { emitChange } from "@/lib/live-events.test-support";
import { credential, defaultMocks, generation, generationPage, renderSection, source } from "./skill2env-feedback.test-support";

beforeEach(() => {
  sessionStorage.clear();
  defaultMocks();
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

/** Opens the real form and selects its one retained SkillHub source. */
async function selectHubSource(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
  await user.click(await screen.findByRole("button", { name: source.name }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Generate Harbor tasks" })).toBeEnabled());
}

it("requires a new preview after editing URL A into URL B and submits only B", async () => {
  const submit = vi.spyOn(skillApi, "generateSkill").mockResolvedValue(generation);
  const a = { ...source, source_kind: "github" as const, source_url: "https://github.com/owner/skills/tree/main/a" };
  const b = { ...a, source_id: "97648bdc-511c-4392-9e63-c0f9566d3d9c", source_url: "https://github.com/owner/skills/tree/main/b", name: "Skill B", skill_path: "b" };
  vi.mocked(skillApi.previewSkillSource).mockResolvedValueOnce([a]).mockResolvedValueOnce([b]);
  const user = userEvent.setup();
  renderSection();
  await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
  await user.selectOptions(await screen.findByLabelText("Skill source"), "github");
  const url = screen.getByLabelText("Public GitHub skill-folder URL");
  await user.type(url, a.source_url);
  await user.click(screen.getByRole("button", { name: "Preview skill" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Generate Harbor tasks" })).toBeEnabled());
  expect(screen.getByLabelText("Skill to convert")).toHaveValue(a.source_id);
  await user.clear(url);
  await user.type(url, b.source_url);
  expect(screen.queryByLabelText("Skill to convert")).not.toBeInTheDocument();
  expect(screen.queryByText(a.description!)).not.toBeInTheDocument();
  const generate = screen.getByRole("button", { name: "Generate Harbor tasks" });
  expect(generate).toBeDisabled();
  await user.click(generate);
  expect(submit).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Preview skill" }));
  await waitFor(() => expect(screen.getByLabelText("Skill to convert")).toHaveValue(b.source_id));
  await waitFor(() => expect(generate).toBeEnabled());
  await user.click(generate);
  await waitFor(() => expect(submit).toHaveBeenCalledWith(expect.objectContaining({ source_id: b.source_id })));
  expect(skillApi.previewSkillSource).toHaveBeenNthCalledWith(1, { kind: "github", value: a.source_url });
  expect(skillApi.previewSkillSource).toHaveBeenNthCalledWith(2, { kind: "github", value: b.source_url });
});

it.each(["github", "skillhub"])("drops the retained ZIP after upload → %s → upload", async (kind) => {
  const user = userEvent.setup();
  renderSection();
  await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
  const selector = await screen.findByLabelText("Skill source");
  await user.selectOptions(selector, "upload");
  const oldFile = new File(["old skill bundle"], "old.zip", { type: "application/zip" });
  await user.upload(screen.getByLabelText("Skill ZIP (up to 32 MiB)"), oldFile);
  expect(screen.getByRole("button", { name: "Preview skill" })).toBeEnabled();
  await user.selectOptions(selector, kind);
  await user.selectOptions(selector, "upload");
  const input = screen.getByLabelText("Skill ZIP (up to 32 MiB)") as HTMLInputElement;
  expect(input.files).toHaveLength(0);
  const preview = screen.getByRole("button", { name: "Preview skill" });
  expect(preview).toBeDisabled();
  await user.click(preview);
  expect(skillApi.previewSkillSource).not.toHaveBeenCalled();
  const replacement = new File(["new skill bundle"], "new.zip", { type: "application/zip" });
  await user.upload(input, replacement);
  await user.click(preview);
  await waitFor(() => expect(skillApi.previewSkillSource).toHaveBeenCalledWith({ kind: "upload", file: replacement }));
  const request = vi.mocked(skillApi.previewSkillSource).mock.calls[0][0];
  expect("file" in request && request.file).toBe(replacement);
  expect("file" in request && request.file).not.toBe(oldFile);
});

it("sends a successful request and unlocks when sessionStorage.setItem throws", async () => {
  const submit = vi.spyOn(skillApi, "generateSkill").mockResolvedValue(generation);
  const user = userEvent.setup();
  renderSection();
  await selectHubSource(user);
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new DOMException("Storage blocked", "SecurityError"); });
  await user.click(screen.getByRole("button", { name: "Generate Harbor tasks" }));
  await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
  expect(submit).toHaveBeenCalledWith(expect.objectContaining({ source_id: source.source_id, credential_id: credential.id }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Generate Harbor tasks" })).toBeEnabled());
  expect(screen.getByLabelText("Skill source")).toBeEnabled();
  expect(screen.queryByRole("button", { name: "Submitting…" })).not.toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("retries the same frozen in-memory payload after an ambiguous failure despite broken storage", async () => {
  const submit = vi.spyOn(skillApi, "generateSkill").mockRejectedValueOnce(new Error("Connection interrupted")).mockResolvedValueOnce(generation);
  const cancel = vi.spyOn(skillApi, "cancelSkillGeneration").mockResolvedValue();
  const user = userEvent.setup();
  renderSection();
  await selectHubSource(user);
  await user.selectOptions(screen.getByLabelText("Task limit"), "3");
  await user.selectOptions(screen.getByLabelText("Reasoning effort"), "high");
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new DOMException("Storage blocked", "SecurityError"); });
  vi.spyOn(Storage.prototype, "removeItem").mockImplementation(() => { throw new DOMException("Storage blocked", "SecurityError"); });
  await user.click(screen.getByRole("button", { name: "Generate Harbor tasks" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Connection interrupted");
  expect(screen.getByRole("alert")).toHaveTextContent("Retry safely with the same request");
  const frozen = submit.mock.calls[0][0];
  expect(frozen).toEqual({ source_id: source.source_id, credential_id: credential.id, model: generation.options.model, reasoning_effort: "high", max_tasks_per_skill: 3, idempotency_key: expect.any(String) });
  for (const label of ["Skill source", "Saved Codex credential", "Model", "Reasoning effort", "Task limit"]) expect(screen.getByLabelText(label)).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "Close Skill2Env" }));
  await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
  await user.click(screen.getByRole("button", { name: "Retry same generation request" }));
  await waitFor(() => expect(submit).toHaveBeenCalledTimes(2));
  expect(submit.mock.calls[1][0]).toEqual(frozen);
  await waitFor(() => expect(screen.getByRole("button", { name: "Generate Harbor tasks" })).toBeEnabled());
  expect(screen.getByLabelText("Task limit")).toHaveValue("3");
  expect(screen.getByLabelText("Reasoning effort")).toHaveValue("high");
  expect(cancel).not.toHaveBeenCalled();
});

it.each(["success", "refusal"])("does not mask a confirmed %s or strand inputs when sessionStorage.removeItem throws", async (outcome) => {
  const submit = vi.spyOn(skillApi, "generateSkill");
  if (outcome === "success") submit.mockResolvedValue(generation);
  else submit.mockRejectedValue(new skillApi.Skill2EnvRequestError("Generation refused: source unavailable", 422));
  const user = userEvent.setup();
  renderSection();
  await selectHubSource(user);
  vi.spyOn(Storage.prototype, "removeItem").mockImplementation(() => { throw new DOMException("Storage blocked", "SecurityError"); });
  await user.click(screen.getByRole("button", { name: "Generate Harbor tasks" }));
  await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(screen.getByRole("button", { name: "Generate Harbor tasks" })).toBeEnabled());
  expect(screen.getByLabelText("Skill source")).toBeEnabled();
  expect(screen.queryByRole("button", { name: "Retry same generation request" })).not.toBeInTheDocument();
  if (outcome === "success") expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  else expect(screen.getByRole("alert")).toHaveTextContent("Generation refused: source unavailable");
});

it("retains entered inputs and keeps following an active generation through close and reopen", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.mocked(skillApi.fetchSkillGenerations).mockResolvedValue(generationPage([generation]));
  const cancel = vi.spyOn(skillApi, "cancelSkillGeneration").mockResolvedValue();
  const user = userEvent.setup();
  const { client } = renderSection();
  await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
  const search = await screen.findByLabelText("Search SkillHub");
  await user.type(search, "code-review");
  await user.selectOptions(screen.getByLabelText("Task limit"), "3");
  expect(await screen.findByText(/running.*planning/)).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Close Skill2Env" }));
  expect(search).not.toBeVisible();
  const completed = { ...generation, status: "succeeded", stage: "completed" };
  vi.mocked(skillApi.fetchSkillGenerations).mockResolvedValue(generationPage([completed]));
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(skillApi.fetchSkillGenerations).toHaveBeenCalledTimes(1);
  await act(async () => { emitChange([`job:${generation.job_id}`]); await vi.advanceTimersByTimeAsync(1); });
  await waitFor(() => expect(skillApi.fetchSkillGenerations).toHaveBeenCalledTimes(2));
  expect(client.getQueryData(["skill2env", "generations", "owner"])).toEqual({ pages: [generationPage([completed])], pageParams: [0] });
  await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
  expect(search).toBeVisible();
  expect(search).toHaveValue("code-review");
  expect(screen.getByLabelText("Task limit")).toHaveValue("3");
  expect(await screen.findByText(/succeeded.*completed/)).toBeVisible();
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(skillApi.fetchSkillGenerations).toHaveBeenCalledTimes(2);
  expect(cancel).not.toHaveBeenCalled();
});
