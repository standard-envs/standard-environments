import { describe, expect, it } from "vitest";

import {
  CORE_SETTINGS_SECTIONS,
  SETTINGS_SECTIONS,
  composeSettingsSections,
  pluginSettingsHref,
  sectionVisibleTo,
  settingsSectionFrom,
  settingsSectionHref,
  type SettingsSectionMeta,
} from "./settings-sections";

describe("settings sections", () => {
  it("reads every registered section from the URL and falls back to credentials", () => {
    for (const section of SETTINGS_SECTIONS) {
      expect(settingsSectionFrom(section.id)).toBe(section.id);
    }
    expect(settingsSectionFrom(undefined)).toBe("credentials");
    expect(settingsSectionFrom("no-such-section")).toBe("credentials");
  });

  it("round-trips a section through its link", () => {
    for (const section of SETTINGS_SECTIONS) {
      const query = new URL(settingsSectionHref(section.id), "http://x").searchParams;
      expect(settingsSectionFrom(query.get("section") ?? undefined)).toBe(section.id);
    }
    expect(settingsSectionHref("credentials")).toBe("/settings");
  });

  it("registers Profile for every account", () => {
    const profile = SETTINGS_SECTIONS.find((section) => section.id === "profile");
    expect(profile).toMatchObject({ label: "Profile", audience: "all" });
    expect(settingsSectionHref("profile")).toBe("/settings?section=profile");
  });

  it("shows Compute usage to the owner alone, as its routes allow", () => {
    const usage = SETTINGS_SECTIONS.find((section) => section.id === "compute-usage");
    expect(usage).toMatchObject({ label: "Compute usage", audience: "owner" });
    expect(sectionVisibleTo("owner", { isAdmin: true, isOwner: false, canWrite: true })).toBe(false);
    expect(sectionVisibleTo("owner", { isAdmin: true, isOwner: true, canWrite: true })).toBe(true);
  });

  it("shows Activity to the owner alone, as its route allows", () => {
    const activity = SETTINGS_SECTIONS.find((section) => section.id === "activity");
    expect(activity).toMatchObject({ label: "Activity", audience: "owner" });
  });

  it("shows Task orgs only to accounts that can write, since its routes need it", () => {
    const orgs = SETTINGS_SECTIONS.find((section) => section.id === "task-orgs");
    expect(orgs).toMatchObject({ label: "Task orgs", audience: "write" });
    expect(sectionVisibleTo("write", { isAdmin: false, isOwner: false, canWrite: false })).toBe(false);
    expect(sectionVisibleTo("write", { isAdmin: false, isOwner: false, canWrite: true })).toBe(true);
  });
});

it("opens Organizations, not Task orgs, from the organizations link", () => {
  expect(settingsSectionFrom("organizations")).toBe("organizations");
  expect(settingsSectionHref("organizations")).toBe("/settings?section=organizations");
});

it("shows Organizations to every account, since each has a personal one and the routes take any session", () => {
  const organizations = SETTINGS_SECTIONS.find((section) => section.id === "organizations");
  expect(organizations).toMatchObject({ label: "Organizations", audience: "all" });
  expect(sectionVisibleTo("all", { isAdmin: false, isOwner: false, canWrite: false })).toBe(true);
});

it("sends a retired Private skill revisions link to the default section", () => {
  expect(settingsSectionFrom("skill-revisions")).toBe("credentials");
});

it("links the Plugins tiles, or one plugin's own settings page", () => {
  expect(pluginSettingsHref()).toBe("/settings?section=plugins");
  expect(pluginSettingsHref("alert-triage")).toBe("/settings?section=plugins&plugin=alert-triage");
});

it("makes Charges accessible from Settings to read-only accounts", () => {
  expect(settingsSectionFrom("charges")).toBe("charges");
  const section = SETTINGS_SECTIONS.find((each) => String(each.id) === "charges");
  expect(section).toBeDefined();
  expect(sectionVisibleTo(section!.audience, { isAdmin: false, isOwner: false, canWrite: false })).toBe(true);
});

it("keeps unique core section ids and composes extra sections without changing public defaults", /** Verify core uniqueness, extra section lookup, href round-trip, and public absence. */ () => {
  const coreIds = CORE_SETTINGS_SECTIONS.map(/** Extract section id. */ (section) => section.id);
  expect(new Set(coreIds).size).toBe(coreIds.length);
  const core = new Set<string>(coreIds);
  expect(SETTINGS_SECTIONS.filter(/** Keep core tabs in display order. */ (section) => core.has(section.id))).toEqual(CORE_SETTINGS_SECTIONS);
  expect(settingsSectionFrom("private-probe")).toBe("credentials");

  const composed = composeSettingsSections([
    { id: "private-probe", label: "Private probe", audience: "owner" },
    { id: "billing&plan#1", label: "Billing & Plan", audience: "owner" },
  ] as const);
  expect(composed.slice(0, CORE_SETTINGS_SECTIONS.length)).toEqual(CORE_SETTINGS_SECTIONS);
  expect(settingsSectionFrom("private-probe", composed)).toBe("private-probe");
  expect(settingsSectionHref("private-probe")).toBe("/settings?section=private-probe");
  const encodedHref = settingsSectionHref("billing&plan#1");
  expect(encodedHref).toBe("/settings?section=billing%26plan%231");
  const encodedQuery = new URL(encodedHref, "http://x").searchParams;
  expect(settingsSectionFrom(encodedQuery.get("section") ?? undefined, composed)).toBe("billing&plan#1");
  expect(settingsSectionFrom("missing", [{ id: "custom-only", label: "Custom only", audience: "owner" }] as const)).toBe("custom-only");
  expect(new Set(composed.map(/** Extract composed id. */ (section) => section.id)).size).toBe(composed.length);

  const widenedCoreCollision: readonly SettingsSectionMeta[] = [
    { id: "profile", label: "Private profile", audience: "owner" },
  ];
  expect(() => composeSettingsSections(widenedCoreCollision)).toThrow("Duplicate settings section id: profile");

  const widenedExtraDuplicate: readonly SettingsSectionMeta[] = [
    { id: "custom-dup", label: "First", audience: "all" },
    { id: "custom-dup", label: "Second", audience: "owner" },
  ];
  expect(() => composeSettingsSections(widenedExtraDuplicate)).toThrow("Duplicate settings section id: custom-dup");
});

it("places extensions before a core tab in registration order and appends unpositioned tabs", () => {
  const sections = composeSettingsSections([
    { id: "first", label: "First", audience: "all", before: "activity" },
    { id: "last", label: "Last", audience: "all" },
    { id: "second", label: "Second", audience: "owner", before: "activity" },
  ]);
  expect(sections.slice(-4).map((section) => section.id)).toEqual(["first", "second", "activity", "last"]);
});

it("keeps the complete Settings order while core works without the four optional panels", () => {
  expect(SETTINGS_SECTIONS.map((section) => section.id)).toEqual([
    "profile", "credentials", "api-keys", "repositories", "organizations", "charges",
    "task-orgs", "dataset-imports", "failed-runs", "plugins", "people", "compute-usage", "activity",
  ]);
  expect(composeSettingsSections([]).map((section) => section.id)).toEqual([
    "profile", "credentials", "api-keys", "repositories", "task-orgs",
    "dataset-imports", "failed-runs", "plugins", "activity",
  ]);
});
