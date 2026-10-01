import { afterEach, describe, expect, it, vi } from "vitest";

import {
  appendGeneratedTask,
  fetchSkillHub,
  fetchSkillTaskHistory,
  generateSkill,
  previewSkillSource,
  Skill2EnvRequestError,
} from "./skill2env-client";

afterEach(() => vi.unstubAllGlobals());

describe("Skill2Env API boundary", () => {
  it("posts ZIP bytes without wrapping archives in JSON or leaking a filename", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValue(new Response(JSON.stringify({ items: [] })));
    vi.stubGlobal("fetch", fetch);
    const file = new File(["zip contents"], "skill.zip", {
      type: "application/zip",
    });
    await previewSkillSource({ kind: "upload", file });
    expect(fetch).toHaveBeenCalledWith(
      expect.stringContaining("/skill2env/sources/upload"),
      expect.objectContaining({
        method: "POST",
        cache: "no-store",
        body: file,
        headers: { "content-type": "application/zip" },
      }),
    );
  });

  it("encodes search and rejects malformed catalog rows instead of presenting unsupported sources", async () => {
    const fetch = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          items: [{ name: "missing source identity" }],
          total: 1,
        }),
      ),
    );
    vi.stubGlobal("fetch", fetch);
    await expect(fetchSkillHub("games & scripts", 20)).rejects.toThrow();
    expect(fetch).toHaveBeenCalledWith(
      expect.stringContaining("q=games+%26+scripts&offset=20&limit=20"),
      expect.objectContaining({ cache: "no-store" }),
    );
  });

  it("preserves an immutable retry envelope and surfaces server refusal status", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValue(
        new Response(
          JSON.stringify({ detail: "Credential cannot access that model" }),
          { status: 409 },
        ),
      );
    vi.stubGlobal("fetch", fetch);
    const input = {
      source_id: "source",
      credential_id: "credential",
      model: "gpt-5.6-sol",
      reasoning_effort: "xhigh",
      max_tasks_per_skill: null,
      idempotency_key: "fixed-intent",
    };
    await expect(generateSkill(input)).rejects.toEqual(
      new Skill2EnvRequestError("Credential cannot access that model", 409),
    );
    expect(fetch).toHaveBeenCalledWith(
      expect.stringContaining("/skill2env/generations"),
      expect.objectContaining({
        body: JSON.stringify(input),
        cache: "no-store",
      }),
    );
  });

  it("appends an exact owned task version without replacing the benchmark order", async () => {
    const fetch = vi.fn().mockResolvedValue(new Response("{}"));
    vi.stubGlobal("fetch", fetch);
    await appendGeneratedTask("benchmark", {
      task_id: "task",
      task_digest: "digest",
    });
    expect(fetch).toHaveBeenCalledWith(
      expect.stringContaining("/custom-benchmarks/benchmark/tasks/append"),
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          tasks: [{ task_id: "task", digest: "digest" }],
        }),
      }),
    );
  });

  it("hides the generated-task panel for ordinary private tasks and keeps infrastructure errors observable", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(
        new Response('{"detail":"ordinary task"}', { status: 404 }),
      )
      .mockResolvedValueOnce(
        new Response('{"detail":"database unavailable"}', { status: 503 }),
      );
    vi.stubGlobal("fetch", fetch);
    await expect(fetchSkillTaskHistory("ordinary-task")).resolves.toBeNull();
    await expect(fetchSkillTaskHistory("generated-task")).rejects.toThrow(
      "database unavailable",
    );
  });
});
