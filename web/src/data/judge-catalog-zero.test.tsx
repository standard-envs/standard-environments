import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { useJudgeSetup } from "@/components/run-setup";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { LISTING_DEADLINE_MS } from "@/lib/harness-versions";
import { ZERO_PENDING } from "@/lib/zero-connection";
import * as api from "./client";
import type { StoredJudgeSource } from "./client";
import { useJudgeCatalog } from "./hooks";

const zero = vi.hoisted(() => ({ judges: vi.fn(), revokedAt: vi.fn((): number | undefined => undefined) }));
vi.mock("@/lib/zero-reads", async (original) => ({
  ...await original<typeof import("@/lib/zero-reads")>(),
  useZeroJudgeSources: zero.judges,
  useZeroReadRevokedAt: zero.revokedAt,
}));

const KEY = "11111111-1111-4111-8111-111111111111";
const OTHER = "22222222-2222-4222-8222-222222222222";

/** One source as `JudgeSourceRead.model_dump` writes it, with every field set. */
function wire(id: string, model: string | null, extra: object = {}) {
  return {
    id, state: model ? "live" : "unavailable", reason: null,
    models: model ? [{ slug: model, efforts: ["low", "high"], default_effort: "high" }] : [],
    label: id.toUpperCase(), credential_provider: "anthropic", access_mode: "subscription_cli", judge_selector: "cli_name",
    credential_required: true, judge_route_prefix: null, own_key_route_prefix: null, credential_kinds: ["oauth_subscription", "api_key"],
    disabled_reason: null, effort_selector: "REWARDKIT_EFFORT", effort_values: ["high", "low"], default_effort: "high", ...extra,
  };
}
type Wire = ReturnType<typeof wire>;

/** The row the worker stores for *source*; a shared one leaves its models to the shared list. */
function stored(source: Wire, position: number, credentialKey = "", shared = false): StoredJudgeSource {
  const { models, ...rest } = source;
  return {
    credentialKey, sourceId: source.id, position, sharedProviderId: shared ? source.id : null,
    source: shared ? rest : source, ...(shared ? { sharedModels: { models } } : {}),
  };
}

const CLAUDE = wire("claude-code", "default-model");
const ROUTER = wire("openrouter", "shared-model", { judge_selector: "provider_route", judge_route_prefix: "openrouter", disabled_reason: "Owner only." });
const PICKED = wire("claude-code", "picked-model");
/** Default rows out of order, the picked key's one override, and another key's. */
const ROWS = [stored(ROUTER, 1, "", true), stored(CLAUDE, 0), stored(PICKED, 0, KEY), stored(wire("claude-code", "other-model"), 0, OTHER)];
/** Zero's answer while both marks are clear. */
const clear = (judgeSources: readonly StoredJudgeSource[] = ROWS, verdicts: readonly object[] = []) =>
  [{ userId: "alice", dirtyVersion: null, cardsVersion: null, judgeSources, verdicts }];
/** Zero's answer while a mark hides the rows; `rebuilding` ends at the shared deadline. */
const marked = (at: number, rebuilding = true) => ({ zeroReadRevokedAt: at, rebuilding });

/** Mount the hook over *first*; `answer` changes what Zero says. */
function mount(first: unknown, credential = "", user = "alice") {
  let current = first;
  zero.judges.mockImplementation(() => current);
  const { client, Wrapper } = liveWrapper();
  const view = renderHook((props: { user: string; credential: string }) => useJudgeCatalog(props.user, props.credential),
    { initialProps: { user, credential }, wrapper: Wrapper });
  return {
    /** The first model of each shown source, in order. */
    models: () => view.result.current.data?.map((source) => source.models[0]?.slug),
    result: view.result,
    /** Change Zero's answer, then the viewer or credential when given. */
    answer: async (next: unknown, props = { user, credential }) => { current = next; view.rerender(props); await settle(); },
    close: () => { view.unmount(); client.clear(); },
  };
}

/** Let effects, the ready frame of a stream REST opened, and settled reads run. */
async function settle() {
  await act(async () => { await vi.advanceTimersByTimeAsync(1); if (streamSubjects().length) markReady(); await vi.advanceTimersByTimeAsync(2); });
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
}

/** Serve `GET /judges/models` with one source whose model is *model*. */
const serve = (model = "rest-model") => vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([{
  id: "claude-code", state: "live", models: [{ slug: model, efforts: [] }], label: "Claude", credentialProvider: "anthropic",
  credentialRequired: true, credentialKinds: ["api_key"],
}]);

beforeEach(() => { vi.useFakeTimers(); installFakeEventSource(); });
afterEach(() => { zero.revokedAt.mockReset(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it.each([
  ["no picked key", "", [CLAUDE, ROUTER]],
  ["the picked key", KEY, [PICKED, ROUTER]],
  ["a key with no stored difference", "33333333-3333-4333-8333-333333333333", [CLAUDE, ROUTER]],
])("shows what REST answers for %s, with no GET", async (_name, credential, sources) => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ sources })));
  const rest = await api.fetchJudgeCatalog(undefined, credential);
  const get = serve();
  const view = mount(clear(), credential);
  try {
    await settle();
    expect(view.result.current.data).toEqual(rest);
    expect(view.models()).toEqual([sources[0]!.models[0]!.slug, "shared-model"]);
    expect(view.result.current).toMatchObject({ isFetching: false, error: null });
    expect(get).not.toHaveBeenCalled();
  } finally { view.close(); }
});

it.each([
  ["no default source is stored yet", [stored(PICKED, 0, KEY)]],
  ["a shared list is missing", [stored(CLAUDE, 0), { ...stored(ROUTER, 1, "", true), sharedModels: undefined }]],
  ["a source is one this page cannot read", [stored(wire("claude-code", "m", { state: "paused" }), 0)]],
])("reads REST once when %s", async (_name, rows) => {
  const get = serve();
  const view = mount(clear(rows));
  try {
    await settle();
    expect(view.models()).toEqual(["rest-model"]);
    expect(get).toHaveBeenCalledTimes(1);
  } finally { view.close(); }
});

it("waits for Zero's first answer without a GET, then keeps the single opening read when Zero has none", async () => {
  const get = serve();
  const view = mount(ZERO_PENDING);
  try {
    await settle();
    expect(view.result.current).toMatchObject({ data: undefined, error: null });
    expect(get).not.toHaveBeenCalled();
    await view.answer(undefined);
    await settle();
    expect(view.models()).toEqual(["rest-model"]);
    expect(get).toHaveBeenCalledTimes(1);
    expect(streamSubjects()).toEqual(["credentials:alice", "endpoints:alice", "platform_models"]);
    await act(async () => { emitChange(["credentials:alice"]); await vi.advanceTimersByTimeAsync(1); });
    expect(get).toHaveBeenCalledTimes(2);
  } finally { view.close(); }
});

it("clears the sources a mark hides and shows the rebuilt ones, with no GET", async () => {
  const get = serve();
  const view = mount(clear());
  try {
    await settle();
    await view.answer(marked(Date.now()));
    expect(view.result.current).toMatchObject({ data: undefined, error: null });
    await view.answer(clear([stored(wire("claude-code", "rebuilt-model"), 0)]));
    expect(view.models()).toEqual(["rebuilt-model"]);
    expect(get).not.toHaveBeenCalled();
  } finally { view.close(); }
});

it.each([
  ["after Zero has answered", true],
  ["before Zero has answered", false],
])("drops an earlier REST answer at a withdrawal %s and reads REST afresh at the deadline", async (_name, answered) => {
  const get = serve("before-revoke");
  const view = mount(undefined);
  try {
    await settle();
    expect(view.models()).toEqual(["before-revoke"]);
    if (answered) await view.answer(clear());
    get.mockImplementation(() => new Promise(() => {}));
    const at = Date.now();
    await view.answer(marked(at));
    expect(view.models()).toBeUndefined();
    await view.answer(marked(at, false));
    await settle();
    expect(view.models()).toBeUndefined();
    expect(get).toHaveBeenCalledTimes(2);
  } finally { view.close(); }
});

it("keeps refused access hidden while Zero still holds rows", async () => {
  const get = vi.spyOn(api, "fetchJudgeCatalog").mockRejectedValue(new api.ApiRequestError("Forbidden", 403));
  const view = mount(undefined);
  try {
    await settle();
    expect(view.result.current.error?.message).toBe("Forbidden");
    await view.answer(clear());
    expect(view.models()).toBeUndefined();
    expect(view.result.current.error?.message).toBe("Forbidden");
    expect(get).toHaveBeenCalled();
  } finally { view.close(); }
});

it("never shows one account's sources to the next", async () => {
  serve();
  const view = mount(clear());
  try {
    await settle();
    await view.answer(clear(), { user: "bob", credential: "" });
    await settle();
    expect(view.models()).toEqual(["rest-model"]);
  } finally { view.close(); }
});

it("restarts a stalled listing wait on Retry without a GET, and keeps it through a rebuild", async () => {
  const get = serve();
  const listing = clear([stored(wire("claude-code", null, { reason: "listing" }), 0)]);
  const view = mount(listing);
  const wait = () => view.result.current.data?.[0]?.listingWait;
  try {
    await settle();
    const since = wait()?.since;
    expect(since).toBeTypeOf("number");
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    await view.answer(marked(Date.now()));
    await view.answer(listing);
    expect(wait()?.since).toBe(since);
    await act(async () => { await vi.advanceTimersByTimeAsync(LISTING_DEADLINE_MS); });
    expect(wait()?.stalled).toBe(true);
    await act(async () => { await view.result.current.refetch(); });
    expect(wait()?.stalled).toBe(false);
    expect(get).not.toHaveBeenCalled();
  } finally { view.close(); }
});

it("asks once for a re-probe when a stored verdict newly says one is due, from the plain read alone", async () => {
  const get = serve();
  const reprobe = vi.spyOn(api, "reprobeAgentEndpoints").mockResolvedValue();
  const due = [{ userId: "alice", context: "trial", harness: "codex", position: 0, verdict: {}, reprobeDue: true }];
  const picked = mount(clear(ROWS, due), KEY);
  await settle();
  expect(reprobe).not.toHaveBeenCalled();
  picked.close();
  const view = mount(clear(ROWS, due));
  try {
    await settle();
    expect(reprobe).toHaveBeenCalledTimes(1);
    await view.answer(marked(Date.now()));
    await view.answer(clear(ROWS, due));
    expect(reprobe).toHaveBeenCalledTimes(1);
    await view.answer(clear(ROWS, []));
    await view.answer(clear(ROWS, due));
    expect(reprobe).toHaveBeenCalledTimes(2);
    // Access granted afresh is a new episode for the same stale row.
    zero.revokedAt.mockReturnValue(Date.now());
    await view.answer(clear(ROWS, due));
    expect(reprobe).toHaveBeenCalledTimes(3);
    expect(get).not.toHaveBeenCalled();
  } finally { view.close(); }
});

it("asks for one re-probe from a judge form with no credential picked, where both of its reads are plain", async () => {
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const reprobe = vi.spyOn(api, "reprobeAgentEndpoints").mockResolvedValue();
  const answer = clear(ROWS, [{ userId: "alice", context: "trial", harness: "codex", position: 0, verdict: {}, reprobeDue: true }]);
  zero.judges.mockImplementation(() => answer);
  const { client, Wrapper } = liveWrapper();
  const view = renderHook(() => useJudgeSetup("alice"), { wrapper: Wrapper });
  try {
    await settle();
    expect(reprobe).toHaveBeenCalledTimes(1);
  } finally { view.unmount(); client.clear(); }
});

it("refuses launch while a rebuild hides the judges, then lets the rebuilt catalog through", async () => {
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const get = serve();
  let current: unknown = clear();
  zero.judges.mockImplementation(() => current);
  const { client, Wrapper } = liveWrapper();
  const view = renderHook(() => useJudgeSetup("alice"), { wrapper: Wrapper });
  try {
    await settle();
    expect(view.result.current.judgeCatalogRefusal).toBeNull();
    current = marked(Date.now()); view.rerender(); await settle();
    expect(view.result.current.judgeCatalogRefusal).toBe("Wait for the judge catalog to load.");
    current = clear(); view.rerender(); await settle();
    expect(view.result.current.judgeCatalogRefusal).toBeNull();
    expect(get).not.toHaveBeenCalled();
  } finally { view.unmount(); client.clear(); }
});
