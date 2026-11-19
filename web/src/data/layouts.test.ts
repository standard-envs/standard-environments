import { describe, expect, it } from "vitest";

import { settingsLayout } from "./layouts";

describe("settings layout", () => {
  it("enables both refresh controls on the shipped credentials instance", () => {
    const credentials = settingsLayout.slots.main.instances.find(
      (instance) => instance.instanceId === "settings-credentials",
    );
    expect(credentials?.moduleId).toBe("credential-vault");
    expect(credentials?.config).toMatchObject({
      allowModelsRefresh: true,
      allowCatalogRefresh: true,
    });
  });
});
