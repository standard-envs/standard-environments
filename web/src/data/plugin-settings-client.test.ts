import { describe, expect, it } from "vitest";

import { pickFromRequest, selectionOf } from "./plugin-settings-client";

const CREDENTIAL = "3f2a1b0c-9d8e-4f7a-8b6c-5d4e3f2a1b0c";

describe("pickFromRequest", () => {
  it("saves a native sign-in as its agent and the catalog's Harbor model name, with its options", () => {
    const target = { harness: "codex", providerModelId: "gpt-6-luna", credentialId: CREDENTIAL, harnessVersion: "0.160.1" };

    const pick = pickFromRequest(
      { selection: "codex", model: "openai/gpt-6-luna", agentOptions: { reasoning_effort: "high" }, credentialId: CREDENTIAL },
      target,
    );

    expect(pick).toEqual({
      agent: "codex",
      model: "openai/gpt-6-luna",
      exact: false,
      credentialId: CREDENTIAL,
      gateway: null,
      agentOptions: { reasoning_effort: "high" },
      harnessVersion: "0.160.1",
      compaction: null,
      pickedModel: "gpt-6-luna",
    });
  });

  it("saves an OpenRouter pick as one exact target on its credential", () => {
    const target = { harness: "aider", providerModelId: "openai/gpt-4.1", credentialId: CREDENTIAL };

    const pick = pickFromRequest({ selection: [target], credentialId: CREDENTIAL }, target);

    expect(pick).toMatchObject({ agent: "aider", model: "openai/gpt-4.1", exact: true, credentialId: CREDENTIAL, gateway: null });
  });

  it("saves a gateway pick as an exact target on the platform route, compaction off when switched off", () => {
    const target = { harness: "goose", providerModelId: "sh-0123abcd-qwen", gateway: "litellm" as const, compaction: false };

    const pick = pickFromRequest({ selection: [target], gateway: "litellm", compaction: { goose: false } }, target);

    expect(pick).toMatchObject({ agent: "goose", exact: true, credentialId: null, gateway: "litellm", compaction: false });
  });
});

describe("selectionOf", () => {
  it("reopens the picker on what was saved, and on nothing when nothing was picked", () => {
    const target = {
      harness: "codex",
      providerModelId: "gpt-6-luna",
      credentialId: CREDENTIAL,
      options: { reasoning_effort: "high" },
      harnessVersion: "0.160.1",
    };
    const saved = pickFromRequest(
      { selection: "codex", model: "openai/gpt-6-luna", agentOptions: { reasoning_effort: "high" }, credentialId: CREDENTIAL },
      target,
    );

    expect(selectionOf(saved)).toEqual(target);
    expect(selectionOf({ ...saved, agent: null })).toBeNull();
  });
});
