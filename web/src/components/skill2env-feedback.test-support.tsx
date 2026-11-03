import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { vi } from "vitest";

import type { Credential } from "@/contracts";
import * as api from "@/data/client";
import * as benchmarkApi from "@/data/custom-benchmarks-client";
import * as skillApi from "@/data/skill2env-client";
import { LiveEventsProvider } from "@/lib/live-events";
import { installFakeEventSource } from "@/lib/live-events.test-support";
import { Skill2EnvSection } from "./skill2env-section";

export const source: skillApi.SkillSource = {
  source_id: "613e8926-45b7-445b-b9c4-c6b108fcb070",
  source_kind: "skillhub",
  source_url: "https://github.com/NVlabs/Skill2Env",
  source_revision: "a".repeat(40),
  skill_path: "SkillHub/test_samples/game-developer",
  name: "Game developer",
  description: "Make games",
  license: "MIT",
  manifest_digest: "a".repeat(64),
  bundle_digest: "b".repeat(64),
  file_count: 4,
  size_bytes: 1024,
};

export const credential: Credential = {
  id: "198c971a-d08f-4a67-a824-09284aa7ea58",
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

export const generation: skillApi.SkillGeneration = {
  generation_id: "d17be6a4-2f2b-4468-a728-06671a86ad31",
  job_id: "635141ca-13e2-4435-8f20-08ac17cad2b1",
  status: "running",
  stage: "planning",
  source,
  options: { model: "gpt-5.6-sol", reasoning_effort: "xhigh", max_tasks_per_skill: null },
  candidates: [],
  created_at: "2026-10-01T12:00:00Z",
  updated_at: "2026-10-01T12:00:00Z",
  error: null,
};

/** Matches the bounded owner-history response emitted by the API. */
export function generationPage(items: skillApi.SkillGeneration[]): skillApi.SkillGenerationPage {
  return { items, total: items.length, limit: 50, offset: 0 };
}

/** Gives each render an isolated owner query cache without automatic retries, inside a fake live stream. */
export function renderSection(userId = "owner", canWrite = true) {
  installFakeEventSource();
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
  return {
    ...render(<QueryClientProvider client={client}><LiveEventsProvider><Skill2EnvSection userId={userId} canWrite={canWrite} /></LiveEventsProvider></QueryClientProvider>),
    client,
  };
}

/** Mocks public API seams with retained source, native credential, and server-default shapes. */
export function defaultMocks() {
  vi.spyOn(skillApi, "fetchSkill2EnvConfig").mockResolvedValue({
    enabled: true,
    default_model: "gpt-5.6-sol",
    default_effort: "xhigh",
    max_upload_bytes: 32 * 1024 * 1024,
    reasoning_efforts: ["low", "medium", "high", "xhigh", "max"],
  });
  vi.spyOn(skillApi, "fetchSkillHub").mockResolvedValue({
    items: [{ path: source.skill_path, name: source.name, description: source.description, license: source.license, source_url: source.source_url, source_revision: source.source_revision! }],
    total: 1,
  });
  vi.spyOn(skillApi, "fetchSkillGenerations").mockResolvedValue(generationPage([]));
  vi.spyOn(skillApi, "fetchSkillSharingRequests").mockResolvedValue([]);
  vi.spyOn(skillApi, "previewSkillSource").mockResolvedValue([source]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([credential]);
  vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([{ id: "codex", state: "live", models: [{ slug: "gpt-5.6-sol", efforts: ["high", "xhigh"] }], label: "Codex", credentialProvider: "openai", credentialRequired: true }]);
  vi.spyOn(benchmarkApi, "fetchCustomBenchmarks").mockResolvedValue([]);
}
