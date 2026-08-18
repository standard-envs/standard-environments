#!/usr/bin/env node
/**
 * Inventory historical trial artifacts and optionally create a scrubbed copy.
 *
 * Originals are never edited or deleted. `--copy-to` must name a path that
 * does not exist, so remediation is an auditable replacement tree rather than
 * an in-place mutation. If any unsupported binary is present, copy mode
 * refuses the whole run: quarantine is by job, not by whichever files happened
 * to be readable.
 *
 * Usage:
 *   node scripts/audit-artifacts.mjs [--secrets-json FILE] [--copy-to DIR] PATH...
 *
 * FILE is a mode-0600 JSON array of current live secret strings. The report
 * records only booleans and safe paths; a credential-bearing path becomes a
 * synthetic file id, and credential values never reach stdout.
 */

import {
  chmodSync,
  existsSync,
  lstatSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  realpathSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { pathToFileURL } from "node:url";

import {
  containsExactSecret,
  isSafeExactSecret,
  redactArtifact,
  redactSecrets,
} from "../src/lib/credential-patterns.mjs";

function filesUnder(path) {
  const info = lstatSync(path);
  // Never follow a link outside the operator-named root, but never silently
  // omit it from the inventory either. `inspect` marks it unsupported and
  // copy mode quarantines the whole job.
  if (info.isSymbolicLink()) return [path];
  if (info.isFile()) return [path];
  if (!info.isDirectory()) return [path];
  return readdirSync(path, { withFileTypes: true }).flatMap((entry) =>
    filesUnder(join(path, entry.name)),
  );
}

function loadSecrets(path) {
  if (path === null) return [];
  const mode = statSync(path).mode & 0o777;
  if ((mode & 0o077) !== 0) {
    throw new Error(`secret inventory must be mode 0600 (found ${mode.toString(8)})`);
  }
  const parsed = JSON.parse(readFileSync(path, "utf8"));
  if (!Array.isArray(parsed) || parsed.some((value) => typeof value !== "string")) {
    throw new TypeError("secret inventory must be a JSON array of strings");
  }
  for (const secret of parsed) {
    if (!isSafeExactSecret(secret)) {
      throw new TypeError("secret inventory contains a value below the scrubber safety floor");
    }
  }
  return parsed;
}

function inspect(path, exactSecrets) {
  const info = lstatSync(path);
  if (!info.isFile()) {
    return {
      path,
      binary: true,
      kind: info.isSymbolicLink() ? "symlink" : "unsupported",
      exactMatch: false,
      shapeOrKeyMatch: false,
      affected: false,
      remediated: null,
    };
  }
  const bytes = readFileSync(path);
  let text;
  try {
    if (bytes.includes(0)) throw new TypeError("NUL byte");
    text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    const exactMatch = exactSecrets.some((secret) => bytes.includes(Buffer.from(secret)));
    return {
      path,
      binary: true,
      kind: "binary",
      exactMatch,
      shapeOrKeyMatch: false,
      affected: exactMatch,
      remediated: null,
    };
  }

  let value;
  try {
    value = JSON.parse(text);
  } catch {
    const shapeOnly = redactSecrets(text);
    const remediated = redactSecrets(text, exactSecrets);
    return {
      path,
      binary: false,
      kind: "text",
      exactMatch: containsExactSecret(text, exactSecrets),
      shapeOrKeyMatch: shapeOnly !== text,
      affected: remediated !== text,
      remediated,
    };
  }

  const shapeOnly = redactArtifact(value);
  const remediated = redactArtifact(value, exactSecrets);
  const canonical = JSON.stringify(value);
  return {
    path,
    binary: false,
    kind: "json",
    exactMatch: containsExactSecret(value, exactSecrets),
    shapeOrKeyMatch: JSON.stringify(shapeOnly) !== canonical,
    affected: JSON.stringify(remediated) !== canonical,
    remediated: `${JSON.stringify(remediated, null, 2)}\n`,
  };
}

function destinationFor(copyTo, root, path, rootsAreUnique) {
  if (lstatSync(root).isFile() && rootsAreUnique) return join(copyTo, basename(path));
  return join(copyTo, basename(root), relative(root, path));
}

function pathContainsSecret(path, exactSecrets) {
  return redactSecrets(path, exactSecrets) !== path;
}

/** Resolve every existing symlinked ancestor while retaining a missing tail. */
function canonicalFuturePath(path) {
  const tail = [];
  let cursor = resolve(path);
  while (!existsSync(cursor)) {
    const parent = dirname(cursor);
    if (parent === cursor) throw new Error("copy destination has no existing ancestor");
    tail.unshift(basename(cursor));
    cursor = parent;
  }
  return resolve(realpathSync(cursor), ...tail);
}

function isWithin(root, candidate) {
  const relation = relative(root, candidate);
  return (
    relation === "" ||
    (relation !== ".." && !relation.startsWith(`..${sep}`) && !isAbsolute(relation))
  );
}

function safePath(path, exactSecrets) {
  const redacted = pathContainsSecret(path, exactSecrets);
  return { path: redacted ? null : path, pathRedacted: redacted };
}

export function auditArtifactPaths(paths, { exactSecrets = [], copyTo = null } = {}) {
  const roots = paths.map((path) => resolve(path));
  if (roots.length === 0) throw new TypeError("at least one artifact path is required");
  const destination = copyTo === null ? null : resolve(copyTo);
  if (destination !== null) {
    if (pathContainsSecret(destination, exactSecrets)) {
      throw new Error("refusing a credential-bearing remediation destination");
    }
    const canonicalDestination = canonicalFuturePath(destination);
    const nested = roots.some(
      (root) =>
        isWithin(root, destination) ||
        isWithin(realpathSync(root), canonicalDestination),
    );
    if (nested) {
      throw new Error("--copy-to must be outside every source root");
    }
    if (existsSync(destination)) {
      throw new Error("--copy-to destination already exists; refusing to overwrite it");
    }
  }

  const inspected = roots.flatMap((root) =>
    filesUnder(root).map((path) => ({
      root,
      pathContainsSecret: pathContainsSecret(path, exactSecrets),
      ...inspect(path, exactSecrets),
    })),
  );
  const binary = inspected.filter((entry) => entry.binary);
  const credentialRoots = roots.filter((root) => pathContainsSecret(root, exactSecrets));
  const credentialPaths = inspected.filter((entry) => entry.pathContainsSecret);
  if (copyTo !== null && (credentialRoots.length > 0 || credentialPaths.length > 0)) {
    throw new Error(
      "refusing remediation with credential-bearing source paths; quarantine the whole job",
    );
  }
  if (copyTo !== null && binary.length > 0) {
    throw new Error(
      `refusing partial remediation: ${binary.length} binary artifact(s) require whole-job quarantine`,
    );
  }

  if (copyTo !== null) {
    const oneFile = roots.length === 1 && lstatSync(roots[0]).isFile();
    const planned = inspected.map((entry) => ({
      entry,
      target: destinationFor(destination, entry.root, entry.path, oneFile),
    }));
    const destinations = new Set(planned.map(({ target }) => target));
    if (destinations.size !== planned.length) {
      const duplicate = planned.find(
        ({ target }, index) => planned.findIndex((item) => item.target === target) !== index,
      );
      if (duplicate !== undefined) {
        throw new Error("two source roots map to the same remediation destination");
      }
    }
    mkdirSync(destination, { recursive: false });
    for (const { entry, target } of planned) {
      mkdirSync(dirname(target), { recursive: true });
      writeFileSync(target, entry.remediated);
      chmodSync(target, statSync(entry.path).mode & 0o777);
    }
  }

  return {
    schemaVersion: 1,
    originalsModified: false,
    roots: roots.map((root, index) => ({
      rootId: `root-${index + 1}`,
      ...safePath(root, exactSecrets),
    })),
    files: inspected.map(
      ({
        root,
        path,
        pathContainsSecret: unsafePath,
        binary: isBinary,
        kind,
        exactMatch,
        shapeOrKeyMatch,
        affected,
      }, index) => ({
        fileId: `file-${index + 1}`,
        rootId: `root-${roots.indexOf(root) + 1}`,
        path: unsafePath ? null : path,
        pathRedacted: unsafePath,
        binary: isBinary,
        kind,
        exactMatch,
        shapeOrKeyMatch,
        affected,
      }),
    ),
    affectedFiles: inspected.filter((entry) => entry.affected).length,
    credentialBearingPaths: credentialRoots.length + credentialPaths.length,
    binaryFiles: binary.length,
    remediationCopy: destination,
  };
}

function parseArguments(argv) {
  const paths = [];
  let secretsPath = null;
  let copyTo = null;
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === "--secrets-json") secretsPath = resolve(argv[++i] ?? "");
    else if (argv[i] === "--copy-to") copyTo = resolve(argv[++i] ?? "");
    else paths.push(resolve(argv[i]));
  }
  return { paths, secretsPath, copyTo };
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const { paths, secretsPath, copyTo } = parseArguments(process.argv.slice(2));
    if (paths.length === 0) {
      console.error(
        "usage: node scripts/audit-artifacts.mjs [--secrets-json FILE] [--copy-to DIR] PATH...",
      );
      process.exit(2);
    }
    const report = auditArtifactPaths(paths, {
      exactSecrets: loadSecrets(secretsPath),
      copyTo,
    });
    console.log(JSON.stringify(report, null, 2));
  } catch {
    // Filesystem errors include the source path, which may itself be the
    // credential we are trying to inventory. The library API retains typed
    // errors for tests; the CLI deliberately emits no user-controlled value.
    console.error("artifact audit failed; no paths or credential values were printed");
    process.exit(2);
  }
}
