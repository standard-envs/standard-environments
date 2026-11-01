import { describe, expect, it } from "vitest";

import { contributorColor, contributorHue, contributorInitials } from "./campaign-contributor";

describe("a contributor's mark", () => {
  it("gives one ref the same colour on every board, from the ref alone", () => {
    const ref = "3f9a0c11b2d4e5f6";

    expect(contributorColor(ref)).toBe(contributorColor(ref));
    expect(contributorHue(ref)).toBeGreaterThanOrEqual(0);
    expect(contributorHue(ref)).toBeLessThan(360);
    expect(contributorHue("aaaaaaaaaaaaaaaa")).not.toBe(contributorHue("bbbbbbbbbbbbbbbb"));
  });

  it("takes first and last initials, two letters of a single name, and a mark for none", () => {
    expect(contributorInitials("David Bednarczyk")).toBe("DB");
    expect(contributorInitials("Ana Maria de Souza")).toBe("AS");
    expect(contributorInitials("Ana")).toBe("AN");
    expect(contributorInitials("  ")).toBe("?");
    expect(contributorInitials(null)).toBe("?");
  });

  it("takes whole characters from a name that starts outside the basic plane", () => {
    expect(contributorInitials("😀 Sam")).toBe("😀S");
    expect(contributorInitials("𠮷田 太郎")).toBe("𠮷太");
    expect(contributorInitials("😀😎")).toBe("😀😎");
  });
});
