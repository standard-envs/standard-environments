import { afterEach, describe, expect, it, vi } from "vitest";

import {
  fetchPluginConversations,
  fetchPluginRunArchive,
  fetchPluginRunFile,
  fetchPluginRunFiles,
  fetchPluginRuns,
  fetchPluginSettings,
  pickFromRequest,
  pluginCursor,
  routeRefusal,
  saveOwnPluginPick,
  savePluginSettings,
  selectionOf,
} from "./plugin-settings-client";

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

describe("routeRefusal", () => {
  const target = { harness: "claude-code", providerModelId: "gpt-6-luna", credentialId: CREDENTIAL };

  it("takes an own-key pick through the gateway, as a native pick, whatever the key's provider", () => {
    expect(routeRefusal({ selection: [target], credentialId: CREDENTIAL, gateway: "litellm" })).toBeNull();
    expect(routeRefusal({ selection: "codex", model: "openai/gpt-6-luna", credentialId: CREDENTIAL })).toBeNull();
  });

  it("refuses a pick on the owner's keys, which names no credential of the admin's own", () => {
    const message = routeRefusal({ selection: [{ harness: "claude-code", gateway: "litellm" }], gateway: "litellm" });

    expect(message).toMatch(/owner's keys/);
    expect(message).not.toMatch(/platform/i);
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

  it("reopens a saved gateway pick as a gateway route", () => {
    const saved = {
      agent: "claude-code",
      model: "openai/gpt-6-luna",
      credentialId: CREDENTIAL,
      agentOptions: {},
      pickedModel: "openai/gpt-6-luna",
      gateway: "litellm" as const,
    };

    expect(selectionOf(saved)?.gateway).toBe("litellm");
    expect(selectionOf({ ...saved, gateway: null })?.gateway).toBeUndefined();
  });
});

const ANALYSIS = "7718d80d-9351-4edb-b264-0d892d36518c";

/** Stub fetch with one response, recording the URLs asked for. */
function stubFetch(response: Response): string[] {
  const urls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      urls.push(url);
      return response;
    }),
  );
  return urls;
}

describe("plugin run reads", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("lists a plugin's runs from its own route and maps the wire fields", async () => {
    const urls = stubFetch(
      Response.json([
        {
          analysis_id: ANALYSIS,
          target_kind: "round",
          status: "ready",
          producer: "run-analysis@0.3.0",
          model: "openai/gpt-6-luna",
          error: null,
          created_at: "2026-10-12T15:55:00Z",
        },
      ]),
    );

    const runs = await fetchPluginRuns("run-analysis");

    expect(urls).toEqual(["/api/ge/settings/plugins/run-analysis/runs"]);
    expect(runs).toEqual([
      {
        analysisId: ANALYSIS,
        targetKind: "round",
        status: "ready",
        producer: "run-analysis@0.3.0",
        model: "openai/gpt-6-luna",
        error: null,
        createdAt: "2026-10-12T15:55:00Z",
      },
    ]);
  });

  it("passes limit and cursor to plugin runs and conversations reads", async () => {
    const cursor = pluginCursor("2026-10-12T15:55:00Z", ANALYSIS);
    const runUrls = stubFetch(Response.json([]));
    await fetchPluginRuns("alert-triage", { limit: 51, cursor });
    expect(runUrls).toEqual([
      `/api/ge/settings/plugins/alert-triage/runs?limit=51&cursor=${encodeURIComponent(cursor)}`,
    ]);

    const convUrls = stubFetch(Response.json([]));
    await fetchPluginConversations("benchmark-builder", { limit: 51, cursor });
    expect(convUrls).toEqual([
      `/api/ge/settings/plugins/benchmark-builder/conversations?limit=51&cursor=${encodeURIComponent(cursor)}`,
    ]);
  });

  it("lists a run's kept files and refuses a listing the API refused", async () => {
    const urls = stubFetch(Response.json(["result.json", "traces/cli/stdout.jsonl"]));
    expect(await fetchPluginRunFiles(ANALYSIS)).toEqual(["result.json", "traces/cli/stdout.jsonl"]);
    expect(urls).toEqual([`/api/ge/settings/plugins/runs/${ANALYSIS}/files`]);

    stubFetch(Response.json({ detail: "no such plugin run" }, { status: 404 }));
    await expect(fetchPluginRunFiles(ANALYSIS)).rejects.toThrow("no such plugin run");
  });

  it("downloads one file by its encoded path under the run's name, and fails on an error", async () => {
    const urls = stubFetch(new Response("{}"));
    const got = await fetchPluginRunFile(ANALYSIS, "traces/home/.codex/sessions/rollout a.jsonl");

    expect(urls).toEqual([`/api/ge/settings/plugins/runs/${ANALYSIS}/files/traces/home/.codex/sessions/rollout%20a.jsonl`]);
    expect(got.filename).toBe(`${ANALYSIS}-rollout a.jsonl`);
    expect(await got.blob.text()).toBe("{}");

    stubFetch(new Response("no", { status: 404 }));
    await expect(fetchPluginRunFile(ANALYSIS, "result.json")).rejects.toThrow("Download failed (404).");
  });

  it("downloads the whole run as one zip named for it, and fails on an error", async () => {
    const urls = stubFetch(new Response("PK"));
    const got = await fetchPluginRunArchive(ANALYSIS);

    expect(urls).toEqual([`/api/ge/settings/plugins/runs/${ANALYSIS}/archive`]);
    expect(got.filename).toBe(`plugin-run-${ANALYSIS}.zip`);

    stubFetch(new Response("nothing kept yet", { status: 404 }));
    await expect(fetchPluginRunArchive(ANALYSIS)).rejects.toThrow("Download failed (404).");
  });
});

const PICK_WIRE = { agent: null, model: null, credential_id: null, agent_options: {}, picked_model: null };
const PLUGIN_WIRE = {
  plugin: "alert-triage",
  title: "Alert triage",
  version: "0.1.0",
  description: "Triage alerts.",
  targets: ["jobs"],
  launch: "admins",
  clis: ["codex"],
  updated_at: null,
  ...PICK_WIRE,
};
const NOTHING = { agent: null, model: null, credentialId: null, agentOptions: {}, pickedModel: null };

describe("plugin settings roles", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("reads each declared role with its own CLIs and pick, and none for a one-pick plugin", async () => {
    stubFetch(
      Response.json([
        { ...PLUGIN_WIRE, roles: [{ role: "graph", clis: ["codex"], ...PICK_WIRE, agent: "codex", credential_id: CREDENTIAL, gateway: "litellm" }] },
        { ...PLUGIN_WIRE, plugin: "run-analysis" },
      ]),
    );

    const [roled, solo] = await fetchPluginSettings();

    expect(roled!.roles).toEqual([{ role: "graph", clis: ["codex"], ...NOTHING, agent: "codex", credentialId: CREDENTIAL, gateway: "litellm" }]);
    expect(solo!.roles).toEqual([]);
  });

  it("saves a person's own pick on the mine route, with no launch switch", async () => {
    const calls: [string, unknown][] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init: RequestInit) => {
        calls.push([url, JSON.parse(String(init.body))]);
        return Response.json({ ...PLUGIN_WIRE, roles: [] });
      }),
    );

    await saveOwnPluginPick("alert-triage", NOTHING);

    expect(calls).toHaveLength(1);
    expect(calls[0]![0]).toMatch(/\/settings\/plugins\/mine\/alert-triage$/);
    expect(calls[0]![1]).toEqual(PICK_WIRE);
  });

  it("writes a role's pick under its name, and nothing about roles for a one-pick plugin", async () => {
    const bodies: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init: RequestInit) => {
        bodies.push(JSON.parse(String(init.body)));
        return Response.json({ ...PLUGIN_WIRE, roles: [] });
      }),
    );

    await savePluginSettings("alert-triage", { launch: "admins", ...NOTHING });
    await savePluginSettings("alert-triage", {
      launch: "admins",
      ...NOTHING,
      rolePicks: { graph: { ...NOTHING, agent: "codex", credentialId: CREDENTIAL } },
    });

    expect(bodies).toEqual([
      { launch: "admins", ...PICK_WIRE },
      { launch: "admins", ...PICK_WIRE, roles: { graph: { ...PICK_WIRE, agent: "codex", credential_id: CREDENTIAL } } },
    ]);
  });
});

it("sends a service clear without resending the role or admin access switch", async () => {
  const bodies: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init: RequestInit) => {
    bodies.push(JSON.parse(String(init.body)));
    return Response.json({
      ...PLUGIN_WIRE,
      service_credentials: [{ name: "linear", title: "Linear key", provider: "linear", kinds: ["api_key"] }],
      service_credential_picks: {},
    });
  }));

  try {
    const cleared = await savePluginSettings("workflow-refinement", {
      serviceCredentialPicks: { linear: null },
    });
    await saveOwnPluginPick("workflow-refinement", {
      serviceCredentialPicks: {},
      rolePicks: { agent: NOTHING },
    });
    expect(bodies).toEqual([
      { service_credential_picks: { linear: null } },
      { roles: { agent: PICK_WIRE }, service_credential_picks: {} },
    ]);
    expect(cleared.serviceCredentials?.[0].provider).toBe("linear");
    expect(cleared.serviceCredentialPicks).toEqual({});
  } finally {
    vi.unstubAllGlobals();
  }
});
