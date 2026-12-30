import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { LoopModelCombobox } from "@/components/loop-model-combobox";
import type { CredentialRead } from "./refinement-client";
import * as api from "./client";
import { usePickerRoster } from "./hooks";

const zero = vi.hoisted(() => ({ verdicts: vi.fn(), cards: vi.fn() }));
vi.mock("@/lib/zero-reads", async (original) => ({
  ...await original<typeof import("@/lib/zero-reads")>(),
  useZeroAgentVerdicts: zero.verdicts,
  useZeroAgentPickCards: zero.cards,
}));

const PICKED = "11111111-1111-4111-8111-111111111111";
const UNPICKED = "22222222-2222-4222-8222-222222222222";
const API_KEY = "44444444-4444-4444-8444-444444444444";
const ANOTHER_ADMINS = "33333333-3333-4333-8333-333333333333";
const SAVED = [{ harness: "codex", credentialId: PICKED }];

/** A stored codex card as the rebuild writes it: it offers three of the account's keys, one a saved pick's. */
function card(model: string, catalog: object = {}) {
  const listed = { state: "credential_derived", choices: [], models_ref: "list", ...catalog };
  return {
    row: {
      name: "codex", state: "available", credential_provider: "openai", credential_kinds: ["oauth_subscription"],
      satisfying_credential_id: PICKED, satisfying_credential_source: "byo_oauth", reason: null,
      credential_choices: [PICKED, UNPICKED].map((id) => ({
        credential_id: id, kind: "oauth_subscription", source: "byo_oauth", label: id, preferred: false, model_catalog: listed,
      })),
      routing: {
        classification: "subscription-cli", routing_mechanism: "external_cli", accepted_providers: [],
        model_name_separator: null, credential_channel: "undetermined", source_sha256: null,
        gateway_blocker: null, gateway_smoke_proven: false, gateway_smoke_model: null,
        evidence_freshness: "fresh", evidence_error: null,
      },
      harness_versions: { versions: ["2.0.0"], newest_version: "2.0.0", synced_at: null },
      model_routes: [{ provider: "openai", credential_id: API_KEY, credential_label: "key", gateway: "litellm", catalog: listed }],
      model_catalog: listed,
    },
    shared_models: {
      list: [{ provider_model_id: model, harbor_model_name: `openai/${model}`, display_name: model, is_free: false, available: true }],
    },
    credential_ids: [PICKED],
  };
}

/** Zero's answer while the account's marker is clean: its cards, landed at *arrivedAt*. */
function clean(stored: unknown, arrivedAt = 1) {
  return [{ userId: "alice", dirtyVersion: null, arrivedAt, cards: stored ? [{ userId: "alice", harness: "codex", card: stored }] : [] }];
}

/** Mount the plugin picker over *picks*; `answer` is what Zero says of the cards, `shown` the model on the card. */
function mountPicker(first: unknown, picks: Parameters<typeof usePickerRoster>[1] = SAVED, pluginPicks = true) {
  let current = first;
  zero.cards.mockImplementation(() => current);
  const { Wrapper, client } = liveWrapper();
  const picker = renderHook(() => usePickerRoster("alice", picks, pluginPicks), { wrapper: Wrapper });
  const [key] = picks.map((pick) => pick.harnessVersion ? `${pick.harness}@${pick.harnessVersion}` : pick.harness);
  return {
    /** The first model of the picked card's row. */
    shown: () => picker.result.current.rows.get(key!)?.modelCatalog.models?.[0]?.providerModelId,
    /** The picked card's row. */
    row: () => picker.result.current.rows.get(key!),
    /** Whether the picker still waits for the first row. */
    pending: () => picker.result.current.pendingRows.has(key!),
    /** Read a row as the selector does when a pick is added. */
    load: (name: string, credentialId: string) => picker.result.current.loadAgentModels(name, credentialId),
    /** Change what Zero answers. */
    answer: (next: unknown) => { current = next; picker.rerender(); },
    /** Unmount and drop the cache. */
    close: () => { picker.unmount(); client.clear(); },
  };
}

/** Serve `GET /agents` rows whose one model is *model*. */
function serveGet(model = "get-model") {
  return vi.spyOn(api, "fetchAgentModels").mockImplementation(async (name, _signal, version) => ({
    name, state: "available", credentialKinds: [],
    routing: { classification: "subscription-cli", acceptedProviders: [], credentialChannel: "undetermined", evidenceFreshness: "fresh" },
    modelCatalog: { state: "credential_derived", choices: [], models: [{ providerModelId: model }] },
    ...(version ? { listedVersion: version } : {}),
  }) as never);
}

/** Hold `GET /agents` open until `land` answers it. */
async function holdGet() {
  const row = await serveGet()("codex");
  let answer!: () => void;
  const get = vi.spyOn(api, "fetchAgentModels").mockImplementation(() => new Promise((resolve) => { answer = () => resolve(row); }));
  get.mockClear();
  return { get, land: () => act(async () => answer()) };
}

afterEach(/** Restore the API spies after each case. */ () => vi.restoreAllMocks());

beforeEach(/** Serve a settled, empty verdict list. */ () => {
  installFakeEventSource();
  zero.verdicts.mockReturnValue([{ userId: "alice", dirtyVersion: null, verdicts: [] }]);
});

it("lists models for twelve offered workflow sign-ins without either agents GET", async () => {
  const payload = card("replica-model");
  const ids = [PICKED, UNPICKED, ...Array.from({ length: 10 }, (_, index) =>
    `55555555-5555-4555-8555-${String(index).padStart(12, "0")}`)];
  const offered = ids.map((id): CredentialRead => ({
    credential_id: id, label: id, kind: "oauth_subscription", provider: "openai",
  }));
  const [choice] = payload.row.credential_choices;
  const workflow = {
    ...payload,
    credential_ids: ids,
    row: {
      ...payload.row,
      credential_choices: ids.map((id) => ({ ...choice!, credential_id: id, label: id })),
    },
  };
  zero.cards.mockReturnValue(clean({ ...payload, workflow }));
  zero.verdicts.mockReturnValue(undefined);
  const models = serveGet("rest-model");
  const verdicts = vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
  const { Wrapper, client } = liveWrapper();
  const page = render(
    <LoopModelCombobox userId="alice" cli="codex" model="current" models={[]} active={PICKED}
      credentials={offered} effort="" onModel={vi.fn()} onEffort={vi.fn()}>
      {(model) => model}
    </LoopModelCombobox>, { wrapper: Wrapper },
  );
  try {
    fireEvent.click(screen.getByRole("button", { name: "Model: current" }));
    expect(await screen.findByRole("option", { name: "replica-model" }, { timeout: 500 })).toBeVisible();
    expect(models).not.toHaveBeenCalled();
    expect(verdicts).not.toHaveBeenCalled();

    zero.cards.mockReturnValue({ zeroReadRevokedAt: Date.now(), rebuilding: true });
    page.rerender(
      <LoopModelCombobox userId="alice" cli="codex" model="current" models={[]} active={PICKED}
        credentials={offered} effort="" onModel={vi.fn()} onEffort={vi.fn()}>
        {(model) => model}
      </LoopModelCombobox>,
    );
    expect(screen.queryByRole("option", { name: "replica-model" })).not.toBeInTheDocument();
    expect(screen.getByText("Loading models…")).toBeVisible();
    expect(models).not.toHaveBeenCalled();
  } finally { page.unmount(); client.clear(); }
});

it("loads an active proxy and an opened gateway list beside a native card without an agents GET", async () => {
  const payload = card("replica-model");
  zero.cards.mockReturnValue(clean({ workflow: payload }));
  zero.verdicts.mockReturnValue(undefined);
  const models = serveGet("rest-model");
  const verdicts = vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
  const detail = vi.spyOn(api, "fetchCredentialModels").mockImplementation(async (id) => {
    const model = id === UNPICKED ? "gpt-5-proxy" : "gateway-model";
    return {
      freshness: "fresh",
      total: 1,
      items: [{
        providerModelId: model,
        harborModelName: `openai/${model}`,
        displayName: model,
        contextLength: null,
        inputModalities: ["text"],
        outputModalities: ["text"],
        supportedParameters: ["reasoning_effort"],
        efforts: ["high"],
        price: null,
        isFree: false,
        available: true,
      }],
    };
  });
  const credentials: CredentialRead[] = [
    { credential_id: PICKED, label: "Native", kind: "oauth_subscription", provider: "openai" },
    { credential_id: UNPICKED, label: "Proxy", kind: "api_proxy", provider: "openai" },
    { credential_id: API_KEY, label: "Gateway", kind: "api_key", provider: "openrouter" },
  ];
  const { Wrapper, client } = liveWrapper();
  const page = render(
    <LoopModelCombobox userId="alice" cli="codex" model="gpt-5-proxy" models={[]} active={UNPICKED}
      credentials={credentials} effort="" onModel={vi.fn()} onEffort={vi.fn()}>
      {(model, effort) => <>{model}{effort}</>}
    </LoopModelCombobox>, { wrapper: Wrapper },
  );
  try {
    expect(await screen.findByRole("option", { name: "high" }, { timeout: 500 })).toBeVisible();
    expect(detail.mock.calls.map(([id]) => id)).toContain(UNPICKED);
    expect(detail.mock.calls.map(([id]) => id)).not.toContain(API_KEY);
    fireEvent.click(screen.getByRole("button", { name: "Model: gpt-5-proxy" }));
    expect(await screen.findByRole("option", { name: "gpt-5-proxy" }, { timeout: 500 })).toBeVisible();
    fireEvent.change(screen.getByRole("combobox", { name: "Credential filter" }), { target: { value: "all" } });
    expect(await screen.findByRole("option", { name: "gateway-model" }, { timeout: 500 })).toBeVisible();
    expect(screen.getByRole("option", { name: "replica-model" })).toBeVisible();
    expect(models).not.toHaveBeenCalled();
    expect(verdicts).not.toHaveBeenCalled();
  } finally { page.unmount(); client.clear(); }
});

it("shows a saved pick's release and models from its stored card with no GET", async () => {
  const get = serveGet();
  const page = mountPicker(clean(card("card-model")));
  try {
    await waitFor(() => expect(page.shown()).toBe("card-model"));
    expect(page.row()?.harnessVersions?.newestVersion).toBe("2.0.0");
    expect(page.row()?.credentialChoices?.[0]?.modelCatalog.models?.[0]?.providerModelId).toBe("card-model");
    expect(get).not.toHaveBeenCalled();
  } finally { page.close(); }
});

it("shows a shared pick on another admin's key from the card, which a GET would add nothing to", async () => {
  const get = serveGet();
  const page = mountPicker(clean(card("card-model")), [{ harness: "codex", credentialId: ANOTHER_ADMINS }]);
  try {
    await waitFor(() => expect(page.shown()).toBe("card-model"));
    expect(get).not.toHaveBeenCalled();
  } finally { page.close(); }
});

it.each([
  ["the account has no card for it", clean(null), SAVED],
  ["this build cannot read the card", clean({ ...card("card-model"), row: { name: "codex" } }), SAVED],
  ["the card lists its models nowhere", clean({ ...card("card-model"), shared_models: {} }), SAVED],
  ["the card is another harness's", clean({ ...card("card-model"), row: { ...card("card-model").row, name: "aider" } }), SAVED],
  ["its sign-in is one the card did not list", clean(card("card-model")), [{ harness: "codex", credentialId: UNPICKED }]],
  ["its API key is one the card did not list", clean(card("card-model")),
    [{ harness: "codex", credentialId: API_KEY, gateway: "litellm" as const, credentialSource: "byo_api_key" as const }]],
  ["it names a release", clean(card("card-model")), [{ harness: "codex", credentialId: PICKED, harnessVersion: "1.0.0" }]],
  ["Zero will not answer", undefined, SAVED],
])("reads GET /agents when %s", async (_why, answer, picks) => {
  const get = serveGet();
  const page = mountPicker(answer, picks);
  try {
    await waitFor(() => expect(page.shown()).toBe("get-model"));
    expect(get).toHaveBeenCalledTimes(1);
  } finally { page.close(); }
});

it("reads GET /agents for a named release while Zero has yet to answer", async () => {
  const get = serveGet();
  const page = mountPicker(ZERO_PENDING, [{ harness: "codex", credentialId: PICKED, harnessVersion: "1.0.0" }]);
  try {
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  } finally { page.close(); }
});

it("leaves the run launcher on GET /agents", async () => {
  const get = serveGet();
  const page = mountPicker(clean(card("card-model")), SAVED, false);
  try {
    await waitFor(() => expect(page.shown()).toBe("get-model"));
    expect(get).toHaveBeenCalledTimes(1);
    expect(zero.cards).toHaveBeenLastCalledWith("alice", false);
  } finally { page.close(); }
});

it("waits for Zero on a first load, then reads GET /agents once it gives up", async () => {
  const get = serveGet();
  const page = mountPicker(ZERO_PENDING);
  try {
    await act(async () => {});
    expect(get).not.toHaveBeenCalled();
    expect(page.row()).toBeUndefined();
    expect(page.pending()).toBe(true);
    page.answer(undefined);
    await waitFor(() => expect(page.shown()).toBe("get-model"));
    expect(page.pending()).toBe(false);
  } finally { page.close(); }
});

it("keeps a shown card through a mark and an outage until the GET arrives", async () => {
  const { get, land } = await holdGet();
  const page = mountPicker(clean(card("card-model")));
  try {
    await waitFor(() => expect(page.shown()).toBe("card-model"));
    page.answer(ZERO_PENDING);
    await act(async () => {});
    expect(page.shown()).toBe("card-model");
    expect(page.pending()).toBe(false);
    expect(get).not.toHaveBeenCalled();
    page.answer(undefined);
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    expect(page.shown()).toBe("card-model");
    await land();
    await waitFor(() => expect(page.shown()).toBe("get-model"));
  } finally { page.close(); }
});

it("shows the later of a card and a GET", async () => {
  serveGet();
  const page = mountPicker(undefined);
  try {
    await waitFor(() => expect(page.shown()).toBe("get-model"));
    page.answer(clean(card("older-card"), 1));
    await act(async () => {});
    expect(page.shown()).toBe("get-model");
    page.answer(clean(card("newer-card"), Date.now() + 60_000));
    await waitFor(() => expect(page.shown()).toBe("newer-card"));
  } finally { page.close(); }
});

it("keeps a card over a GET that was running when it arrived, and gives it to whoever awaits that GET", async () => {
  const { get, land } = await holdGet();
  const page = mountPicker(undefined);
  try {
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    const added = page.load("codex", PICKED);
    page.answer(clean(card("card-model")));
    await waitFor(() => expect(page.shown()).toBe("card-model"));
    await land();
    await act(() => new Promise((resolve) => setTimeout(resolve, 5)));
    expect(page.shown()).toBe("card-model");
    expect((await added).modelCatalog.models?.[0]?.providerModelId).toBe("card-model");
    expect(get).toHaveBeenCalledTimes(1);
  } finally { page.close(); }
});

it("drops a shown card at once when the Zero read is revoked, until GET /agents answers", async () => {
  const { get, land } = await holdGet();
  const page = mountPicker(clean(card("card-model")));
  try {
    await waitFor(() => expect(page.shown()).toBe("card-model"));
    page.answer({ zeroReadRevokedAt: 42 });
    expect(page.row()).toBeUndefined();
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    expect(page.row()).toBeUndefined();
    await land();
    await waitFor(() => expect(page.shown()).toBe("get-model"));
  } finally { page.close(); }
});

it("counts a card's wait on the main VM from the first card that was listing", async () => {
  serveGet();
  const listing = { reason: "listing", user_listed: true };
  const page = mountPicker(clean(card("card-model", listing), 1));
  try {
    await waitFor(() => expect(page.row()?.listingWait).toMatchObject({ stalled: false }));
    const since = page.row()!.listingWait!.since;
    await new Promise((resolve) => setTimeout(resolve, 5));
    page.answer(clean(card("next-model", listing), 2));
    await waitFor(() => expect(page.shown()).toBe("next-model"));
    expect(page.row()?.listingWait).toEqual({ since, stalled: false });
    page.answer(clean(card("listed-model"), 3));
    await waitFor(() => expect(page.shown()).toBe("listed-model"));
    expect(page.row()?.listingWait).toBeUndefined();
  } finally { page.close(); }
});
