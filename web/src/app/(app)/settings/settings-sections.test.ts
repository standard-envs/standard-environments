import { describe, expect, it } from "vitest";

import {
  SETTINGS_SECTIONS,
  settingsSectionFrom,
  settingsSectionHref,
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
});
