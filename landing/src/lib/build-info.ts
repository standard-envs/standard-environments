// Facts about this build that a draft page records, so a review round can name the exact text it was sent with.
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

/** The commit this build is made from, or "unknown" outside a git checkout. */
export const BUILD_COMMIT = (() => {
  try {
    return execFileSync("git", ["rev-parse", "HEAD"], { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] }).trim();
  } catch {
    return "unknown";
  }
})();

/** Today in New York as a UTC midnight, like the frontmatter dates: the date a draft shows. */
export const BUILD_DAY = new Date(`${new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" }).format(new Date())}T00:00:00Z`);

/** SHA-256 hex of a post's whole source file, frontmatter included. */
export function sourceSha256(filePath: string): string {
  return createHash("sha256").update(readFileSync(resolve(filePath))).digest("hex");
}
