import { act, cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as api from "@/data/client";
import * as skillApi from "@/data/skill2env-client";
import {
  credential,
  defaultMocks,
  generation,
  renderSection,
  source,
} from "./skill2env-feedback.test-support";

const defaultModel = generation.options.model;
const otherModel = "gpt-5-other";
const converterEfforts = ["low", "medium", "high", "xhigh", "max"];

/** Replaces the public catalog response with valid native model entries. */
function catalog(models: { slug: string; efforts: string[] }[]) {
  vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([
    {
      id: "codex",
      label: "Codex",
      credentialProvider: "openai",
      credentialKinds: ["oauth_subscription", "api_key"],
      credentialRequired: true,
      state: "live",
      models,
    },
  ]);
}

/** Opens the tool and chooses a retained source through its public controls. */
async function chooseSkill() {
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Open Skill2Env" }));
  await user.click(await screen.findByRole("button", { name: source.name }));
  await waitFor(() =>
    expect(screen.getByLabelText("Skill to convert")).toHaveValue(source.source_id),
  );
  await waitFor(() => expect(screen.getByLabelText("Model")).toBeEnabled());
  return user;
}

/** Reads only the effort choices the user can actually select. */
function effortOptions() {
  return within(screen.getByLabelText("Reasoning effort"))
    .queryAllByRole("option")
    .map((option) => (option as HTMLOptionElement).value);
}

/** Verifies the displayed choice and actual admitted submission envelope agree. */
async function submit(user: ReturnType<typeof userEvent.setup>, model: string, effort: string) {
  expect(screen.getByLabelText("Model")).toHaveValue(model);
  expect(screen.getByLabelText("Reasoning effort")).toHaveValue(effort);
  const generate = screen.getByRole("button", { name: "Generate Harbor tasks" });
  expect(generate).toBeEnabled();
  await user.click(generate);
  await waitFor(() => expect(skillApi.generateSkill).toHaveBeenCalledExactlyOnceWith({
    source_id: source.source_id,
    credential_id: credential.id,
    model,
    reasoning_effort: effort,
    max_tasks_per_skill: null,
    idempotency_key: expect.any(String),
  }));
}

beforeEach(() => {
  sessionStorage.clear();
  defaultMocks();
  vi.spyOn(skillApi, "generateSkill").mockImplementation(async (input) => ({
    ...generation,
    options: {
      model: input.model,
      reasoning_effort: input.reasoning_effort,
      max_tasks_per_skill: input.max_tasks_per_skill,
    },
  }));
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it.each(["xhigh", "medium"])(
  "allows configured %s effort when the native model has no effort restriction",
  async (effort) => {
    catalog([{ slug: defaultModel, efforts: [] }]);
    renderSection();
    const user = await chooseSkill();
    expect(effortOptions()).toEqual(converterEfforts);
    if (effort !== "xhigh") {
      await user.selectOptions(screen.getByLabelText("Reasoning effort"), effort);
    }
    await submit(user, defaultModel, effort);
  },
);

it("offers only the nonempty native/converter intersection, omitting unsupported defaults", async () => {
  catalog([{ slug: defaultModel, efforts: ["high", "ultra"] }]);
  renderSection();
  const user = await chooseSkill();
  expect(effortOptions()).toEqual(["high"]);
  await submit(user, defaultModel, "high");
});

it.each(["xhigh", "medium"])(
  "reconciles a previous explicit effort to a new model's sole %s choice",
  async (nextEffort) => {
    catalog([
      { slug: defaultModel, efforts: ["high", "xhigh"] },
      { slug: otherModel, efforts: [nextEffort] },
    ]);
    renderSection();
    const user = await chooseSkill();
    await user.selectOptions(screen.getByLabelText("Reasoning effort"), "high");
    expect(screen.getByRole("button", { name: "Generate Harbor tasks" })).toBeEnabled();
    await user.selectOptions(screen.getByLabelText("Model"), otherModel);
    expect(effortOptions()).toEqual([nextEffort]);
    await submit(user, otherModel, nextEffort);
  },
);

it("reconciles an asynchronously refreshed catalog before displaying or submitting stale effort", async () => {
  const view = renderSection();
  const user = await chooseSkill();
  await user.selectOptions(screen.getByLabelText("Reasoning effort"), "high");
  catalog([{ slug: defaultModel, efforts: ["medium", "ultra"] }]);
  await act(async () => {
    await view.client.invalidateQueries({ queryKey: ["skill2env", "models"] });
  });
  expect(api.fetchJudgeCatalog).toHaveBeenCalledTimes(2);
  await waitFor(() => expect(effortOptions()).toEqual(["medium"]));
  await submit(user, defaultModel, "medium");
});

it("preserves a still-supported explicit choice after catalog refresh", async () => {
  const view = renderSection();
  const user = await chooseSkill();
  await user.selectOptions(screen.getByLabelText("Reasoning effort"), "high");
  catalog([{ slug: defaultModel, efforts: ["medium", "high", "xhigh"] }]);
  await act(async () => {
    await view.client.invalidateQueries({ queryKey: ["skill2env", "models"] });
  });
  expect(api.fetchJudgeCatalog).toHaveBeenCalledTimes(2);
  await waitFor(() => expect(effortOptions()).toEqual(["medium", "high", "xhigh"]));
  await submit(user, defaultModel, "high");
});

it("refuses generation when nonempty native efforts have no converter intersection", async () => {
  catalog([{ slug: defaultModel, efforts: ["ultra"] }]);
  renderSection();
  await chooseSkill();
  expect(screen.getByRole("button", { name: "Generate Harbor tasks" })).toBeDisabled();
  expect(skillApi.generateSkill).not.toHaveBeenCalled();
});
