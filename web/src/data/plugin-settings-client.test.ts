import { describe, expect, it } from "vitest";

import { pickFromRequest, selectionOf } from "./plugin-settings-client";

const CREDENTIAL = "3f2a1b0c-9d8e-4f7a-8b6c-5d4e3f2a1b0c";

describe("pickFromRequest", () => {
  it("saves a native sign-in as its agent and the catalog's Harbor model name, with its options", () => {
    const target = { harness: "codex", providerModelId: "gpt-6-luna", credentialId: CREDENTIAL };

    const pick = pickFromRequest(
      { selection: "codex", model: "openai/gpt-6-luna", agentOptions: { reasoning_effort: "high" }, credentialId: CREDENTIAL },
      target,
    );

    expect(pick).toEqual({
      agent: "codex",
      model: "openai/gpt-6-luna",
      credentialId: CREDENTIAL,
      agentOptions: { reasoning_effort: "high" },
      pickedModel: "gpt-6-luna",
    });
  });

  it("saves the picked model when the request names none, as an exact target's does", () => {
    const target = { harness: "codex", providerModelId: "gpt-6-luna", credentialId: CREDENTIAL };

    const pick = pickFromRequest({ selection: [target], credentialId: CREDENTIAL }, target);

    expect(pick).toEqual({
      agent: "codex",
      model: "gpt-6-luna",
      credentialId: CREDENTIAL,
      agentOptions: {},
      pickedModel: "gpt-6-luna",
    });
  });
});

describe("selectionOf", () => {
  it("reopens the picker on what was saved, and on nothing when nothing was picked", () => {
    const target = {
      harness: "codex",
      providerModelId: "gpt-6-luna",
      credentialId: CREDENTIAL,
      options: { reasoning_effort: "high" },
    };
    const saved = pickFromRequest(
      { selection: "codex", model: "openai/gpt-6-luna", agentOptions: { reasoning_effort: "high" }, credentialId: CREDENTIAL },
      target,
    );

    expect(selectionOf(saved)).toEqual(target);
    expect(selectionOf({ ...saved, agent: null })).toBeNull();
  });
});
