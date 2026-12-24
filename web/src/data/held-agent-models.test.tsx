import { act, render, renderHook, waitFor } from "@testing-library/react";
import type { QueryClient } from "@tanstack/react-query";
import { useEffect } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { model, nativeRouteFixtures, openRouterAgent } from "@/components/agent-selector.test-support";
import type { AgentRosterEntry } from "@/contracts";
import { emitChange, FakeSource, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

import * as api from "./client";
import { queryKeys, usePickerRoster } from "./hooks";

const VIEWER = "held-viewer";
const OWN = "sign-in-a";
const OTHER = "sign-in-b";
const { credential } = nativeRouteFixtures();
/** Every subject whose change makes a card old. */
const SUBJECTS = [`credentials:${VIEWER}`, `endpoints:${VIEWER}`, `listings:${VIEWER}`, "platform_models"];

/** A card on the viewer's preferred key, `OWN`, whose list holds one model. */
const row = (name: string, only: string): AgentRosterEntry => openRouterAgent(name, [model(only)], OWN);

/** The names of the models a card's own list holds. */
const listed = (held?: AgentRosterEntry) => held?.modelCatalog.choices;

/** The picker with a ready stream, where each card read answers what `answer` says. */
async function picker(client?: QueryClient) {
  const { client: used, Wrapper } = liveWrapper(client);
  const mounted = renderHook(() => usePickerRoster(VIEWER, []), { wrapper: Wrapper });
  await waitFor(() => expect(streamSubjects()).toEqual(SUBJECTS));
  act(() => markReady());
  /** What the page holds for a pick naming this key, with this vault. */
  const held = (credentialId?: string, vault = [credential(OWN, "Own")]) =>
    mounted.result.current.heldAgentModels("goose", credentialId, vault);
  /** Read the card as a pick does. */
  const read = (credentialId?: string) => act(() => mounted.result.current.loadAgentModels("goose", credentialId));
  return { client: used, held, read, ...mounted };
}

let answer: (name: string) => AgentRosterEntry | Promise<AgentRosterEntry>;

beforeEach(() => {
  installFakeEventSource();
  vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
  answer = (name) => row(name, "vendor/first");
  vi.spyOn(api, "fetchAgentModels").mockImplementation(async (name) => answer(name));
});
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); });

describe("heldAgentModels", () => {
  it("holds nothing before the first read, and the read's row after it", async () => {
    const { held, read } = await picker();
    expect(held()).toBeUndefined();
    await read();
    expect(listed(held())).toEqual(["vendor/first"]);
  });

  it.each(SUBJECTS)("counts a card as old from a %s change until it is read again", async (subject) => {
    const { held, read } = await picker();
    await read();
    await act(async () => emitChange([subject]));
    expect(held()).toBeUndefined();
    answer = (name) => row(name, "vendor/second");
    await read();
    expect(listed(held())).toEqual(["vendor/second"]);
  });

  it.each(SUBJECTS)("counts a card as old when %s changed while its read ran", async (subject) => {
    const { held, result } = await picker();
    let land!: (row: AgentRosterEntry) => void;
    answer = () => new Promise((resolve) => { land = resolve; });
    let reading!: Promise<AgentRosterEntry>;
    await act(async () => { reading = result.current.loadAgentModels("goose"); });
    await act(async () => { emitChange([subject]); land(row("goose", "vendor/before")); await reading; });
    expect(held()).toBeUndefined();
  });

  it.each(SUBJECTS)("counts a card as old at once from a %s change, while another card's read still runs", async (subject) => {
    const { held, read, result } = await picker();
    await read();
    let land!: (row: AgentRosterEntry) => void;
    answer = () => new Promise((resolve) => { land = resolve; });
    let reading!: Promise<AgentRosterEntry>;
    await act(async () => { reading = result.current.loadAgentModels("codex"); });
    expect(held()).toBeDefined();
    // The page marks its rows old only after that read has answered.
    await act(async () => emitChange([subject]));
    expect(held()).toBeUndefined();
    await act(async () => { land(row("codex", "vendor/first")); await reading; });
  });

  it("holds nothing while the stream is down, nor after it is back until the card is read again", async () => {
    const { held, read } = await picker();
    await read();
    const stream = FakeSource.instances.at(-1)!;
    act(() => stream.onerror?.());
    expect(held()).toBeUndefined();
    await act(async () => stream.emit("ready"));
    expect(held()).toBeUndefined();
    await read();
    expect(listed(held())).toEqual(["vendor/first"]);
  });

  it("holds nothing from a read that began before the server listened", async () => {
    const { Wrapper } = liveWrapper();
    const { result } = renderHook(() => usePickerRoster(VIEWER, []), { wrapper: Wrapper });
    await waitFor(() => expect(streamSubjects()).toEqual(SUBJECTS));
    await act(() => result.current.loadAgentModels("goose"));
    const held = () => result.current.heldAgentModels("goose", undefined, []);
    expect(held()).toBeUndefined();
    act(() => markReady());
    expect(held()).toBeUndefined();
  });

  it("holds what a second box reads on a stream already up, and nothing read before it opened", async () => {
    const boxes: Record<string, ReturnType<typeof usePickerRoster>> = {};
    /** One harness box on the page. */
    function Box({ name }: { name: string }) {
      const picker = usePickerRoster(VIEWER, []);
      useEffect(() => { boxes[name] = picker; });
      return null;
    }
    const { rerender } = render(<Box name="one" />, { wrapper: liveWrapper().Wrapper });
    await waitFor(() => expect(streamSubjects()).toEqual(SUBJECTS));
    act(() => markReady());
    await act(() => boxes.one!.loadAgentModels("goose"));
    rerender(<><Box name="one" /><Box name="two" /></>);
    const held = () => boxes.two!.heldAgentModels("goose", undefined, []);
    expect(held()).toBeUndefined();
    await act(() => boxes.two!.loadAgentModels("goose"));
    expect(listed(held())).toEqual(["vendor/first"]);
  });

  it("holds nothing another page's picker read", async () => {
    const first = await picker();
    await first.read();
    first.unmount();
    const second = await picker(first.client);
    expect(second.held()).toBeUndefined();
  });

  it("holds nothing once the tab itself marked the card old, or its last read failed", async () => {
    const { client, held, read, result } = await picker();
    await read();
    await act(() => client.invalidateQueries({ queryKey: ["agents", VIEWER, "models"] }));
    expect(held()).toBeUndefined();
    await read();
    expect(held()).toBeDefined();
    answer = () => { throw new api.ApiRequestError("refused", 403); };
    await act(() => result.current.loadAgentModels("goose").catch(() => undefined));
    expect(held()).toBeUndefined();
  });

  it.each([
    ["the preferred key's", OWN, OWN],
    ["a key's the harness never offers", "another-providers-key", "another-providers-key"],
    ["a key's, for a pick naming none", OWN, undefined],
    ["the one naming none, for a pick on the preferred key", undefined, OWN],
  ])("holds nothing once a read has failed, whichever row it was for: %s", async (_which, failing, picked) => {
    const { held, read, result } = await picker();
    await read();
    await read("another-providers-key");
    expect(held(picked)).toBeDefined();
    await new Promise((settle) => setTimeout(settle, 2));
    answer = () => { throw new api.ApiRequestError("down", 403); };
    await act(() => result.current.loadAgentModels("goose", failing).catch(() => undefined));
    expect(held(picked)).toBeUndefined();
    await new Promise((settle) => setTimeout(settle, 2));
    answer = (name) => row(name, "vendor/second");
    await read(picked);
    expect(listed(held(picked))).toEqual(["vendor/second"]);
  });

  it("waits on a tie: a read numbered as the last change is not newer than it", async () => {
    const numbered = vi.spyOn(api, "nextPickerReadSequence").mockReturnValue(7);
    const { held, read } = await picker();
    await read();
    expect(held()).toBeUndefined();
    numbered.mockReturnValue(8);
    await read();
    expect(held()).toBeDefined();
  });

  it("waits on a tie: a key that ended as the read began, or ends now", async () => {
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-24T12:00:00Z") });
    const { held, read } = await picker();
    /** The vault with its key ending at this time. */
    const ending = (expiresAt: string) => [credential(OWN, "Own", { expiresAt })];
    await read();
    vi.setSystemTime(new Date("2026-12-24T12:05:00Z"));
    expect(held(undefined, ending("2026-12-24T12:00:00Z"))).toBeUndefined();
    expect(held(undefined, ending("2026-12-24T12:05:00Z"))).toBeUndefined();
    expect(held(undefined, ending("2026-12-24T11:59:59.999Z"))).toBeDefined();
    expect(held(undefined, ending("2026-12-24T12:05:00.001Z"))).toBeDefined();
  });

  it("waits on a tie: a read that failed in the millisecond the row's own read began", async () => {
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-24T12:00:00Z") });
    const { held, read, result } = await picker();
    await read();
    expect(held(OWN)).toBeDefined();
    answer = () => { throw new api.ApiRequestError("down", 403); };
    await act(() => result.current.loadAgentModels("goose", OWN).catch(() => undefined));
    expect(held(OWN)).toBeUndefined();
  });

  it("counts a card as old once a key has expired since it was read, never for one that lapsed before", async () => {
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-24T12:00:00Z") });
    const { held, read } = await picker();
    /** The vault with its key ending at this time. */
    const ending = (expiresAt: string) => [credential(OWN, "Own", { expiresAt })];
    await read();
    expect(held(undefined, ending("2026-12-24T12:05:00Z"))).toBeDefined();
    // A sign-in that each launch refreshes stays on a fresh card past its token's end.
    expect(held(undefined, ending("2026-12-24T11:59:00Z"))).toBeDefined();
    vi.setSystemTime(new Date("2026-12-24T12:06:00Z"));
    expect(held(undefined, ending("2026-12-24T12:05:00Z"))).toBeUndefined();
    expect(held(undefined, ending("2026-12-24T12:07:00Z"))).toBeDefined();
  });

  it("holds nothing while the vault is unread, since a key's end is unknown", async () => {
    const { read, result } = await picker();
    await read();
    expect(result.current.heldAgentModels("goose", undefined, undefined)).toBeUndefined();
  });

  it("answers for a key the harness prefers or never offers, and not for one whose list it left out", async () => {
    const choice = { kind: "api_key" as const, source: "byo_api_key" as const, label: "Key", modelCatalog: row("goose", "x").modelCatalog };
    answer = (name) => ({
      ...row(name, "vendor/first"),
      credentialChoices: [{ ...choice, credentialId: OWN }, { ...choice, credentialId: OTHER }],
    }) as unknown as AgentRosterEntry;
    const { held, read } = await picker();
    await read();
    expect(listed(held(OWN))).toEqual(["vendor/first"]);
    expect(listed(held("another-providers-key"))).toEqual(["vendor/first"]);
    expect(held(OTHER)).toBeUndefined();
    await read(OTHER);
    expect(listed(held(OTHER))).toEqual(["vendor/first"]);
  });

  it("brings a read naming another key to the preferred key's card too", async () => {
    const { client, read } = await picker();
    await read();
    answer = (name) => row(name, "vendor/second");
    await new Promise((settle) => setTimeout(settle, 2));
    await read("another-providers-key");
    expect(listed(client.getQueryData(queryKeys.agentModels(VIEWER, "goose", undefined, false, OWN)))).toEqual(["vendor/second"]);
  });
});
