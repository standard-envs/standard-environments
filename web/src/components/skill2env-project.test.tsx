import { cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import * as api from "@/data/skill2env-client";
import { defaultMocks, generation, renderSection } from "./skill2env-feedback.test-support";

beforeEach(() => { sessionStorage.clear(); defaultMocks(); });
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("retains the supplied repository, commits and assignment across uncertain retries", async () => {
  const submit = vi.spyOn(api, "generateSkill").mockRejectedValueOnce(new Error("Lost response")).mockResolvedValue(generation);
  renderSection();
  await userEvent.click(screen.getByRole("button", { name: "Open Skill2Env" }));
  await userEvent.click(await screen.findByRole("button", { name: "Game developer" }));
  await userEvent.click(screen.getByText("Use a project at a commit (optional)"));
  await userEvent.type(screen.getByLabelText("Project repository URL"), "https://github.com/theskumar/python-dotenv");
  await userEvent.type(screen.getByLabelText("Target commit SHA"), "2592a17ebc2ac1381aa30c48d7ff2005cc8be5f6");
  await userEvent.type(screen.getByLabelText("Comparison commit SHA (optional)"), "751f8c148222e58aa173c83c4e5e6cfccb2cc124");
  await userEvent.type(screen.getByLabelText("Assignment"), "Review the actual diff.");
  await userEvent.click(screen.getByRole("button", { name: "Generate Harbor tasks" }));
  await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
  const request = submit.mock.calls[0][0];
  expect(request.project).toEqual({ repository_url: "https://github.com/theskumar/python-dotenv", commit: "2592a17ebc2ac1381aa30c48d7ff2005cc8be5f6", comparison_commit: "751f8c148222e58aa173c83c4e5e6cfccb2cc124" });
  expect(request.assignment).toBe("Review the actual diff.");
  expect(JSON.parse(sessionStorage.getItem("skill2env:owner")!)).toEqual(request);
  await userEvent.click(screen.getByRole("button", { name: /Retry/ }));
  await waitFor(() => expect(submit).toHaveBeenCalledTimes(2));
  expect(submit.mock.calls[1][0]).toEqual(request);
});

 it("requires a repository instead of silently discarding partial project input", async () => {
  const submit = vi.spyOn(api, "generateSkill").mockResolvedValue(generation);
  renderSection();
  await userEvent.click(screen.getByRole("button", { name: "Open Skill2Env" }));
  await userEvent.click(await screen.findByRole("button", { name: "Game developer" }));
  await userEvent.click(screen.getByText("Use a project at a commit (optional)"));
  await userEvent.type(screen.getByLabelText("Target commit SHA"), "a".repeat(40));
  expect(screen.getByLabelText("Project repository URL")).toBeRequired();
  await userEvent.click(screen.getByRole("button", { name: "Generate Harbor tasks" }));
  expect(submit).not.toHaveBeenCalled();
 });
