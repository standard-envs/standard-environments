import { describe, expect, it } from "vitest";

import { harborPickFromRows, pluginCardsFromRows, type PluginRows } from "./plugin-cards-zero";

const SAVED_AT = "2026-12-03T12:00:00.000Z";

/** A stored card as the API writes it at start: the manifest's facts and declared roles. */
function card(plugin: string, launch: string, roles: { role: string; clis: string[] }[] = []) {
  return {
    plugin,
    launch,
    card: {
      plugin, title: plugin, version: "0.1.0", description: "A plugin.", targets: ["trial"], conversational: false,
      external: false, launch_levels: ["everyone", "admins", "off"], clis: ["codex"], sources: null, sign_ins: [], roles,
    },
  };
}

/** One saved pick's columns as the replica holds them, told apart by its model. */
function pick(model: string, viaGateway = false) {
  return {
    agent: "codex", model, pickedModel: model, agentOptions: {}, credentialId: "3f2a1b0c-9d8e-4f7a-8b6c-5d4e3f2a1b0c",
    viaGateway, updatedAt: Date.parse(SAVED_AT),
  };
}

/** The replica as a dev holds it: every card, the viewer's picks and the shared ones. */
function rows(harborLaunch = "admins"): PluginRows {
  return {
    cards: [
      card("run-analysis", "everyone"),
      card("alert-triage", "admins", [{ role: "triage", clis: ["codex"] }, { role: "fixer", clis: ["codex"] }]),
      { plugin: "harbor-checks", launch: harborLaunch, card: { plugin: "harbor-checks", clis: ["antigravity-cli"] } },
    ],
    picks: [
      { userId: "me", plugin: "run-analysis", role: "default", ...pick("own", true) },
      { userId: "other", plugin: "run-analysis", role: "default", ...pick("theirs") },
      { userId: "me", plugin: "harbor-checks", role: "checker", ...pick("own-checker") },
    ],
    settings: [
      { plugin: "run-analysis", ...pick("shared") },
      { plugin: "harbor-checks", ...pick("shared-checker") },
    ],
    roles: [{ plugin: "alert-triage", role: "fixer", ...pick("shared-fixer") }],
  };
}

describe("plugin cards from the replica", () => {
  it("gives an admin their own pick on an everyone card and the shared picks on a closed one", () => {
    const cards = pluginCardsFromRows(rows(), { userId: "me", admin: true });

    expect(cards?.map((each) => each.plugin)).toEqual(["alert-triage", "run-analysis"]);
    expect(cards?.[1]).toMatchObject({ model: "own", gateway: "litellm", updatedAt: SAVED_AT });
    expect(cards?.[0]).toMatchObject({ model: null, agentOptions: {}, updatedAt: null, gateway: null });
    expect(cards?.[0].roles?.map((role) => [role.role, role.model])).toEqual([["triage", null], ["fixer", "shared-fixer"]]);
  });

  it("gives anyone else only the cards open to everyone", () => {
    const cards = pluginCardsFromRows(rows(), { userId: "me", admin: false });

    expect(cards?.map((each) => [each.plugin, each.model])).toEqual([["run-analysis", "own"]]);
  });

  it("gives an admin the shared pick on a closed card with no roles", () => {
    const closed = { ...rows(), cards: [card("run-analysis", "admins")] };

    expect(pluginCardsFromRows(closed, { userId: "me", admin: true })?.[0]).toMatchObject({
      agent: "codex", model: "shared", pickedModel: "shared", credentialId: pick("shared").credentialId, gateway: null,
    });
  });

  it("gives an admin their own picks on an own-picks card that is not open to everyone", () => {
    const refinement = card("workflow-refinement", "admins", [{ role: "agent", clis: ["codex"] }]);
    const own = {
      ...rows(),
      cards: [{ ...refinement, card: { ...refinement.card, external: true, own_picks: true } }],
      picks: [{ userId: "me", plugin: "workflow-refinement", role: "agent", ...pick("own") }],
      roles: [{ plugin: "workflow-refinement", role: "agent", ...pick("shared") }],
    };

    expect(pluginCardsFromRows(own, { userId: "me", admin: true })?.[0].roles?.[0].model).toBe("own");
  });

  it.each([
    { admin: true, launch: "admins", model: "shared-checker" },
    { admin: false, launch: "admins", model: "own-checker" },
    { admin: true, launch: "everyone", model: "own-checker" },
  ])("shows Harbor checks' $model to admin=$admin while the switch is $launch", ({ admin, launch, model }) => {
    expect(harborPickFromRows(rows(launch), { userId: "me", admin })).toMatchObject({
      model, launch, clis: ["antigravity-cli"],
    });
  });

  it("answers nothing for a stored card it cannot read, so REST does", () => {
    const broken = { ...rows(), cards: [{ plugin: "run-analysis", launch: "everyone", card: { title: "only" } }] };

    expect(pluginCardsFromRows(broken, { userId: "me", admin: true })).toBeUndefined();
  });
});

it("keeps a deleted service reference distinct from the next viewer's unset slot", () => {
  const stored = card("workflow-refinement", "everyone", [{ role: "agent", clis: ["codex"] }]);
  const replica = {
    ...rows(),
    cards: [{ ...stored, card: {
      ...stored.card,
      service_credentials: [{ name: "linear", title: "Linear key", provider: "linear", kinds: ["api_key"] }],
    } }],
    serviceCredentials: [
      { userId: "me", plugin: stored.plugin, slot: "linear", credentialId: null },
      { userId: "me", plugin: stored.plugin, slot: "retired", credentialId: pick("retired").credentialId },
      { userId: "other", plugin: stored.plugin, slot: "linear", credentialId: pick("other").credentialId },
    ],
  };

  expect(pluginCardsFromRows(replica, { userId: "me", admin: false })?.[0].serviceCredentialPicks).toEqual({ linear: null });
  expect(pluginCardsFromRows(replica, { userId: "other", admin: true })?.[0].serviceCredentialPicks).toEqual({
    linear: pick("other").credentialId,
  });
  expect(pluginCardsFromRows(replica, { userId: "unset", admin: true })?.[0].serviceCredentialPicks).toEqual({});
});
