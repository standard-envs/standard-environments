// Builds the site for a test case into ~/.cache/ge-landing-tests/<case>/ and reads its output.
import { spawnSync } from "node:child_process";
import { existsSync, readFileSync, rmSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const landing = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const cacheRoot = join(homedir(), ".cache", "ge-landing-tests");

/** Runs `astro build` for one case; `content` names a folder under tests/fixtures, or null for real content. */
export function buildSite(name, content = null) {
  const out = join(cacheRoot, name, "dist");
  rmSync(join(cacheRoot, name), { recursive: true, force: true });
  const env = { ...process.env, GE_ASTRO_CACHE: join(cacheRoot, name, "cache") };
  if (content) env.GE_BLOG_CONTENT = join(landing, "tests", "fixtures", content);
  const run = spawnSync(join(landing, "node_modules", ".bin", "astro"), ["build", "--outDir", out], {
    cwd: landing,
    env,
    encoding: "utf8",
  });
  return { out, status: run.status, log: `${run.stdout}\n${run.stderr}` };
}

/** Reads a built file relative to the output folder, or returns null when it was not written. */
export function readBuilt(out, path) {
  const file = join(out, path);
  return existsSync(file) ? readFileSync(file, "utf8") : null;
}
