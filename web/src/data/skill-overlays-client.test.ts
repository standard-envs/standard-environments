// @vitest-environment node
import { describe, expect, it, vi } from "vitest";

import {
  packTarGz,
  skillOverlayFiles,
  uploadSkillOverlay,
  type PickedFile,
} from "./skill-overlays-client";

/** Files as a folder picker reports them, the picked folder's name first. */
function picked(paths: readonly string[]): PickedFile[] {
  return paths.map((path) => ({ path, file: new Blob([`# ${path}\n`]) }));
}

/** The regular-file names and sizes a ustar archive holds, read header by header. */
async function tarEntries(gzip: Blob): Promise<[string, number][]> {
  const raw = new Uint8Array(
    await new Response(
      gzip.stream().pipeThrough(new DecompressionStream("gzip")),
    ).arrayBuffer(),
  );
  const text = (start: number, length: number) =>
    new TextDecoder()
      .decode(raw.subarray(start, start + length))
      .replace(/\0[\s\S]*$/, "");
  const entries: [string, number][] = [];
  for (let offset = 0; offset < raw.length && raw[offset] !== 0;) {
    const prefix = text(offset + 345, 155);
    const name = text(offset, 100);
    const size = Number.parseInt(text(offset + 124, 12), 8);
    entries.push([prefix ? `${prefix}/${name}` : name, size]);
    offset += 512 + Math.ceil(size / 512) * 512;
  }
  return entries;
}

describe("skill overlay upload", () => {
  it("keeps each skill folder's files and drops what a local run leaves", () => {
    const files = skillOverlayFiles(
      picked([
        "skills/README.md",
        "skills/.DS_Store",
        "skills/review-security/SKILL.md",
        "skills/review-security/references/owasp.md",
        "skills/review-orchestrator/SKILL.md",
        "skills/review-orchestrator/scripts/aggregate.py",
        "skills/review-orchestrator/scripts/__pycache__/aggregate.cpython-314.pyc",
      ]),
    );

    expect(files.map(({ path }) => path)).toEqual([
      "review-orchestrator/SKILL.md",
      "review-orchestrator/scripts/aggregate.py",
      "review-security/SKILL.md",
      "review-security/references/owasp.md",
    ]);
  });

  it("uploads a single picked skill under its own name", () => {
    const files = skillOverlayFiles(
      picked([
        "review-security/SKILL.md",
        "review-security/references/owasp.md",
      ]),
    );

    expect(files.map(({ path }) => path)).toEqual([
      "review-security/SKILL.md",
      "review-security/references/owasp.md",
    ]);
  });

  it("refuses a folder without a SKILL.md before uploading", () => {
    expect(() =>
      skillOverlayFiles(
        picked([
          "skills/review-security/SKILL.md",
          "skills/review-tests/notes.md",
        ]),
      ),
    ).toThrow("No SKILL.md in: review-tests");
    expect(() => skillOverlayFiles(picked(["skills/README.md"]))).toThrow(
      "holds no skill folder",
    );
  });

  it("archives a script that starts with #! as executable, everything else 0644", async () => {
    const files: PickedFile[] = [
      { path: "review-tests/SKILL.md", file: new Blob(["# Tests\n"]) },
      { path: "review-tests/scripts/check.sh", file: new Blob(["#!/bin/sh\nexit 0\n"]) },
    ];

    const raw = new Uint8Array(
      await new Response(
        (await packTarGz(files)).stream().pipeThrough(new DecompressionStream("gzip")),
      ).arrayBuffer(),
    );
    const mode = (offset: number) => new TextDecoder().decode(raw.subarray(offset + 100, offset + 107));

    expect(mode(0)).toBe("0000644");
    expect(mode(1024)).toBe("0000755");
  });

  it("refuses an overlay past the server's 64 MiB cap before packing it", () => {
    const big = new Blob([new Uint8Array(64 * 1024 * 1024)]);
    expect(() =>
      skillOverlayFiles([
        { path: "skills/review-security/SKILL.md", file: new Blob(["# s\n"]) },
        { path: "skills/review-security/references/big.bin", file: big },
      ]),
    ).toThrow("over the 64 MiB upload limit");
  });

  it("refuses a packed archive past the wire cap though its files fit", async () => {
    // 4,999 incompressible 13,414-byte files sit about 50 KB under 64 MiB; their
    // compressed tar headers and gzip framing add more than that.
    const picked: PickedFile[] = [{ path: "skills/many/SKILL.md", file: new Blob(["# s\n"]) }];
    for (let index = 0; index < 4_999; index += 1) {
      const bytes = crypto.getRandomValues(new Uint8Array(13_414));
      picked.push({ path: `skills/many/references/${index}.bin`, file: new Blob([bytes]) });
    }
    const send = vi.spyOn(globalThis, "fetch");

    await expect(uploadSkillOverlay({ picked })).rejects.toThrow(
      "over the 64 MiB upload limit",
    );
    expect(send).not.toHaveBeenCalled();
    send.mockRestore();
  }, 60_000);

  it("refuses a folder name the server refuses, before uploading", () => {
    expect(() =>
      skillOverlayFiles(picked(["skills/a..b/SKILL.md", "skills/-x/SKILL.md"])),
    ).toThrow("Not a skill folder name: -x, a..b");
  });

  it("packs a tar.gz the server's reader lists file by file", async () => {
    const long = `review-language/references/${"a".repeat(90)}.md`;
    const files = picked(["review-security/SKILL.md", long]);

    const entries = await tarEntries(await packTarGz(files));

    expect(entries).toEqual([
      ["review-security/SKILL.md", "# review-security/SKILL.md\n".length],
      [long, `# ${long}\n`.length],
    ]);
  });
});
