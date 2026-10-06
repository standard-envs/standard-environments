import { afterEach, describe, expect, it, vi } from "vitest";

import {
  appendGeneratedTask,
  fetchSkillHub,
  fetchSkillGenerations,
  fetchSkillTaskHistory,
  generateSkill,
  previewSkillSource,
  Skill2EnvRequestError,
} from "./skill2env-client";

afterEach(() => vi.unstubAllGlobals());

describe("Skill2Env API boundary", () => {
  it("retains the owned source ID when reading conversion history", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
      items: [{
        generation_id: "generation", job_id: "job", status: "succeeded", stage: "completed",
        source: {
          source_id: "owned-source", source_kind: "upload", source_url: null, source_revision: null,
          skill_path: "review", name: "review", description: "", license: "unknown",
          manifest_digest: "a".repeat(64), bundle_digest: "b".repeat(64), file_count: 1, size_bytes: 10,
        },
        options: { model: "gpt-5.6-sol", reasoning_effort: "high", max_tasks_per_skill: 1 },
        candidates: [], created_at: "2026-10-01T12:00:00Z", updated_at: "2026-10-01T12:00:00Z", error: null,
      }],
      total: 51, limit: 50, offset: 50,
    }))));
    const rows = await fetchSkillGenerations(50);
    expect(rows.items[0].source.source_id).toBe("owned-source");
    expect(rows).toMatchObject({ total: 51, limit: 50, offset: 50 });
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining("offset=50&limit=50"), expect.objectContaining({ cache: "no-store" }));
  });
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
