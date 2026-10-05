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
  closeSync,
  constants,
  existsSync,
  fchmodSync,
  lstatSync,
  mkdirSync,
  mkdtempSync,
  openSync,
  readFileSync,
  readdirSync,
  realpathSync,
  rmSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { pathToFileURL } from "node:url";
import { crc32, inflateRawSync } from "node:zlib";

import {
  containsExactSecret,
  isSafeExactSecret,
  redactArtifact,
  redactJsonText,
  redactSecrets,
} from "../src/lib/credential-patterns.mjs";

const MAX_COMPRESSED_ARCHIVE_BYTES = 64 * 1024 * 1024;
const MAX_NONARCHIVE_BYTES = 16 * 1024 * 1024;
const MAX_ARCHIVE_OUTPUT_BYTES = 16 * 1024 * 1024;
const MAX_ARCHIVE_MEMBER_BYTES = 8 * 1024 * 1024;
const MAX_ARCHIVE_ENTRIES = 10_000;
const INCOMPLETE_REMEDIATION_MARKER = ".ge-remediation-incomplete";

function result({ exactMatch, shapeOrKeyMatch, complete = true, ...rest }) {
  const matched = exactMatch || shapeOrKeyMatch;
  return {
    ...rest,
    exactMatch,
    shapeOrKeyMatch,
    status: complete ? (matched ? "affected" : "clean") : "unknown",
    inspectionComplete: complete,
    // `false` is reserved for a complete inspection. An unsupported or
    // over-limit payload is unknown, never silently called unaffected.
    affected: matched ? true : complete ? false : null,
  };
}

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

function hasDuplicateJsonKeys(text) {
  let cursor = 0;
  let duplicate = false;
  const whitespace = () => {
    while (/\s/u.test(text[cursor] ?? "")) cursor += 1;
  };
  const string = () => {
    const start = cursor;
    cursor += 1;
    while (cursor < text.length) {
      if (text[cursor] === "\\") {
        cursor += 2;
      } else if (text[cursor] === '"') {
        cursor += 1;
        return JSON.parse(text.slice(start, cursor));
      } else {
        cursor += 1;
      }
    }
    throw new Error("unterminated JSON string");
  };
  const value = () => {
    whitespace();
    if (text[cursor] === "{") {
      cursor += 1;
      whitespace();
      const keys = new Set();
      if (text[cursor] === "}") {
        cursor += 1;
        return;
      }
      while (true) {
        whitespace();
        const key = string();
        if (keys.has(key)) duplicate = true;
        keys.add(key);
        whitespace();
        if (text[cursor] !== ":") throw new Error("invalid JSON object");
        cursor += 1;
        value();
        whitespace();
        if (text[cursor] === "}") {
          cursor += 1;
          return;
        }
        if (text[cursor] !== ",") throw new Error("invalid JSON object");
        cursor += 1;
      }
    }
    if (text[cursor] === "[") {
      cursor += 1;
      whitespace();
      if (text[cursor] === "]") {
        cursor += 1;
        return;
      }
      while (true) {
        value();
        whitespace();
        if (text[cursor] === "]") {
          cursor += 1;
          return;
        }
        if (text[cursor] !== ",") throw new Error("invalid JSON array");
        cursor += 1;
      }
    }
    if (text[cursor] === '"') {
      string();
      return;
    }
    const primitive = text.slice(cursor).match(/^(?:true|false|null|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?)/u);
    if (primitive === null) throw new Error("invalid JSON primitive");
    cursor += primitive[0].length;
  };
  value();
  whitespace();
  if (cursor !== text.length) throw new Error("trailing JSON data");
  return duplicate;
}

function inspectBytes(bytes, exactSecrets) {
  let text;
  try {
    if (bytes.includes(0)) throw new TypeError("NUL byte");
    text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    const exactMatch = exactSecrets.some((secret) => bytes.includes(Buffer.from(secret)));
    return result({
      binary: true,
      kind: "binary",
      exactMatch,
      shapeOrKeyMatch: false,
      // Finding a registered value proves the file is affected, but it does
      // not make the opaque remainder inspectable. Positive binary matches
      // therefore remain affected *and* unknown/quarantine-required.
      complete: false,
      remediated: null,
    });
  }

  let value;
  try {
    value = JSON.parse(text);
  } catch {
    const shapeOnly = redactSecrets(text);
    const remediated = redactSecrets(text, exactSecrets);
    return result({
      binary: false,
      kind: "text",
      exactMatch: containsExactSecret(text, exactSecrets),
      shapeOrKeyMatch: shapeOnly !== text,
      remediated,
    });
  }

  const duplicateKeys = hasDuplicateJsonKeys(text);
  const rawShapeOnly = redactSecrets(text);
  const rawRemediated = redactJsonText(text, exactSecrets);
  const shapeOnly = redactArtifact(value);
  const canonical = JSON.stringify(value);
  let remediated = rawRemediated;
  try {
    if (hasDuplicateJsonKeys(rawRemediated)) {
      throw new Error("credential redaction would create duplicate JSON keys");
    }
    const reparsed = JSON.parse(rawRemediated);
    if (JSON.stringify(redactArtifact(reparsed, exactSecrets)) !== JSON.stringify(reparsed)) {
      remediated = null;
    }
  } catch {
    // Replacing a whole structured credential in raw text can make JSON invalid.
    // Refuse copy remediation rather than reserializing and changing unrelated
    // numeric lexemes, whitespace, ordering, or duplicate-key semantics.
    remediated = null;
  }
  return result({
    binary: false,
    kind: "json",
    exactMatch:
      containsExactSecret(text, exactSecrets) || containsExactSecret(value, exactSecrets),
    shapeOrKeyMatch: rawShapeOnly !== text || JSON.stringify(shapeOnly) !== canonical,
    complete: !duplicateKeys,
    duplicateKeys,
    remediated: duplicateKeys ? null : remediated,
  });
}

function nulTerminated(bytes, start, end) {
  const nul = bytes.indexOf(0, start);
  if (nul < 0 || nul >= end) throw new Error("unterminated archive header field");
  return { value: bytes.subarray(start, nul).toString("latin1"), next: nul + 1 };
}

function gzipMetadata(bytes) {
  if (bytes.length < 10 || bytes[0] !== 0x1f || bytes[1] !== 0x8b || bytes[2] !== 8) {
    throw new Error("invalid gzip header");
  }
  const flags = bytes[3];
  if ((flags & 0xe0) !== 0) throw new Error("reserved gzip flags");
  if ((flags & 0x04) !== 0) throw new Error("unsupported gzip extra field");
  let cursor = 10;
  const metadata = [];
  if ((flags & 0x08) !== 0) {
    const field = nulTerminated(bytes, cursor, bytes.length);
    metadata.push({ value: field.value, path: true });
    cursor = field.next;
  }
  if ((flags & 0x10) !== 0) {
    const field = nulTerminated(bytes, cursor, bytes.length);
    metadata.push({ value: field.value, path: false });
    cursor = field.next;
  }
  if ((flags & 0x02) !== 0) throw new Error("unsupported gzip header checksum");
  return { metadata, payloadStart: cursor };
}

function tarString(block, start, length) {
  const field = block.subarray(start, start + length);
  const nul = field.indexOf(0);
  return new TextDecoder("utf-8", { fatal: true }).decode(
    nul === -1 ? field : field.subarray(0, nul),
  );
}

function tarOctal(block, start, length) {
  const raw = tarString(block, start, length).trim();
  if (!/^[0-7]+$/.test(raw)) throw new Error("unsupported tar numeric field");
  const value = Number.parseInt(raw, 8);
  if (!Number.isSafeInteger(value)) throw new Error("unsafe tar numeric field");
  return value;
}

function safeArchiveName(name) {
  if (name === "" || name.startsWith("/") || name.split("/").includes("..")) {
    throw new Error("unsafe archive member path");
  }
}

function inspectRejectedTarBytes(bytes, exactSecrets) {
  const text = bytes.toString("latin1");
  return {
    exactMatch:
      exactSecrets.some((secret) => bytes.includes(Buffer.from(secret))) ||
      containsExactSecret(text, exactSecrets),
    shapeOrKeyMatch: redactSecrets(text) !== text,
  };
}

function inspectTar(bytes, exactSecrets) {
  let cursor = 0;
  let entries = 0;
  let exactMatch = false;
  let shapeOrKeyMatch = false;
  try {
    while (cursor + 512 <= bytes.length) {
      const header = bytes.subarray(cursor, cursor + 512);
      if (header.every((byte) => byte === 0)) {
        if (bytes.subarray(cursor).some((byte) => byte !== 0)) {
          throw new Error("non-zero bytes after tar terminator");
        }
        return { exactMatch, shapeOrKeyMatch, inspectionComplete: true };
      }
      entries += 1;
      if (entries > MAX_ARCHIVE_ENTRIES) throw new Error("archive entry limit exceeded");

      // Every header byte is artifact content, including fields this strict
      // reader does not semantically consume and bytes after a field's NUL.
      // Scan the full block so a valid archive cannot hide a credential in
      // linkname, owner/group names, or implementation-specific extensions.
      const headerInspection = inspectRejectedTarBytes(header, exactSecrets);
      exactMatch ||= headerInspection.exactMatch;
      shapeOrKeyMatch ||= headerInspection.shapeOrKeyMatch;

      const recordedChecksum = tarOctal(header, 148, 8);
      let computedChecksum = 0;
      for (let index = 0; index < 512; index += 1) {
        computedChecksum += index >= 148 && index < 156 ? 0x20 : header[index];
      }
      if (recordedChecksum !== computedChecksum) throw new Error("invalid tar checksum");

      const name = tarString(header, 0, 100);
      const prefix = tarString(header, 345, 155);
      const memberName = prefix === "" ? name : `${prefix}/${name}`;
      safeArchiveName(memberName);
      exactMatch ||= containsExactSecret(memberName, exactSecrets);
      shapeOrKeyMatch ||= redactSecrets(memberName) !== memberName;

      const size = tarOctal(header, 124, 12);
      if (size > MAX_ARCHIVE_MEMBER_BYTES) throw new Error("archive member limit exceeded");
      const dataStart = cursor + 512;
      const dataEnd = dataStart + size;
      if (dataEnd > bytes.length) throw new Error("truncated tar member");
      const type = header[156];
      if (type === 0 || type === 0x30) {
        const inspected = inspectBytes(bytes.subarray(dataStart, dataEnd), exactSecrets);
        exactMatch ||= inspected.exactMatch;
        shapeOrKeyMatch ||= inspected.shapeOrKeyMatch;
        if (!inspected.inspectionComplete) throw new Error("unsupported binary tar member");
      } else if (type === 0x35) {
        if (size !== 0) {
          const inspected = inspectRejectedTarBytes(
            bytes.subarray(dataStart, dataEnd),
            exactSecrets,
          );
          exactMatch ||= inspected.exactMatch;
          shapeOrKeyMatch ||= inspected.shapeOrKeyMatch;
          throw new Error("tar directory member has a body");
        }
      } else {
        // Links and extension records can redirect or rename later members. A
        // parser that does not fully implement them must fail closed.
        const inspected = inspectRejectedTarBytes(
          bytes.subarray(dataStart, dataEnd),
          exactSecrets,
        );
        exactMatch ||= inspected.exactMatch;
        shapeOrKeyMatch ||= inspected.shapeOrKeyMatch;
        throw new Error("unsupported tar member type");
      }
      const paddedEnd = dataStart + Math.ceil(size / 512) * 512;
      if (paddedEnd > bytes.length) throw new Error("truncated tar member padding");
      const padding = bytes.subarray(dataEnd, paddedEnd);
      if (padding.some((byte) => byte !== 0)) {
        const inspected = inspectRejectedTarBytes(padding, exactSecrets);
        exactMatch ||= inspected.exactMatch;
        shapeOrKeyMatch ||= inspected.shapeOrKeyMatch;
        throw new Error("non-zero tar member padding");
      }
      cursor = paddedEnd;
    }
    throw new Error("tar archive has no complete terminator");
  } catch {
    // An incomplete scan is still allowed to prove a positive. Preserve all
    // matches accumulated before the member that forced fail-closed unknown;
    // dropping them would suppress the credential-rotation trigger.
    const rejected = inspectRejectedTarBytes(bytes, exactSecrets);
    exactMatch ||= rejected.exactMatch;
    shapeOrKeyMatch ||= rejected.shapeOrKeyMatch;
    return { exactMatch, shapeOrKeyMatch, inspectionComplete: false };
  }
}

function inspectArchive(path, bytes, exactSecrets) {
  let headerExact = false;
  let headerShape = false;
  try {
    const { metadata, payloadStart } = gzipMetadata(bytes);
    for (const { value, path: isPath } of metadata) {
      if (isPath) safeArchiveName(value);
      headerExact ||= containsExactSecret(value, exactSecrets);
      headerShape ||= redactSecrets(value) !== value;
    }
    const inflated = inflateRawSync(bytes.subarray(payloadStart), {
      info: true,
      maxOutputLength: MAX_ARCHIVE_OUTPUT_BYTES,
    });
    const unpacked = inflated.buffer;
    const trailerStart = payloadStart + inflated.engine.bytesWritten;
    if (trailerStart + 8 !== bytes.length) {
      throw new Error("trailing or concatenated gzip data");
    }
    if (bytes.readUInt32LE(trailerStart) !== crc32(unpacked)) {
      throw new Error("invalid gzip payload checksum");
    }
    if (bytes.readUInt32LE(trailerStart + 4) !== (unpacked.length >>> 0)) {
      throw new Error("invalid gzip payload size");
    }
    const tar = path.toLowerCase().endsWith(".tar.gz") || path.toLowerCase().endsWith(".tgz");
    const inspected = tar ? inspectTar(unpacked, exactSecrets) : inspectBytes(unpacked, exactSecrets);
    return result({
      binary: true,
      kind: tar ? "tar-gzip" : "gzip",
      exactMatch: headerExact || inspected.exactMatch,
      shapeOrKeyMatch: headerShape || inspected.shapeOrKeyMatch,
      complete: inspected.inspectionComplete,
      remediated: null,
    });
  } catch {
    const rawExact = exactSecrets.some((secret) => bytes.includes(Buffer.from(secret)));
    return result({
      binary: true,
      kind: "archive-unknown",
      exactMatch: headerExact || rawExact,
      shapeOrKeyMatch: headerShape,
      complete: false,
      remediated: null,
    });
  }
}

function inspect(path, exactSecrets) {
  const info = lstatSync(path);
  if (basename(path) === INCOMPLETE_REMEDIATION_MARKER) {
    return result({
      path,
      binary: false,
      kind: "incomplete-remediation",
      exactMatch: false,
      shapeOrKeyMatch: false,
      complete: false,
      remediated: null,
    });
  }
  if (!info.isFile()) {
    return result({
      path,
      binary: true,
      kind: info.isSymbolicLink() ? "symlink" : "unsupported",
      exactMatch: false,
      shapeOrKeyMatch: false,
      complete: false,
      remediated: null,
    });
  }
  const archive = /(?:\.tar\.gz|\.tgz|\.gz)$/i.test(path);
  if (archive && info.size > MAX_COMPRESSED_ARCHIVE_BYTES) {
    return result({
      path,
      binary: true,
      kind: "archive-unknown",
      exactMatch: false,
      shapeOrKeyMatch: false,
      complete: false,
      remediated: null,
    });
  }
  if (!archive && info.size > MAX_NONARCHIVE_BYTES) {
    return result({
      path,
      binary: true,
      kind: "oversized",
      exactMatch: false,
      shapeOrKeyMatch: false,
      complete: false,
      remediated: null,
    });
  }
  const bytes = readFileSync(path);
  return {
    path,
    ...(archive ? inspectArchive(path, bytes, exactSecrets) : inspectBytes(bytes, exactSecrets)),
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

function directoryIdentity(
  path,
  { requirePrivate = false, requireTrustedParent = false } = {},
) {
  const info = lstatSync(path);
  if (info.isSymbolicLink() || !info.isDirectory()) {
    throw new Error("remediation reservation is no longer a real directory");
  }
  const mode = info.mode & 0o777;
  if (requirePrivate && mode !== 0o700) {
    throw new Error("remediation reservation must remain owner-private (mode 0700)");
  }
  if (requireTrustedParent) {
    if ((mode & 0o022) !== 0) {
      throw new Error("remediation parent must not be writable by group or other users");
    }
    if (typeof process.getuid === "function" && info.uid !== process.getuid()) {
      throw new Error("remediation parent must be owned by the current user");
    }
  }
  return { dev: info.dev, ino: info.ino, canonical: realpathSync(path) };
}

export function publishRemediation(
  staging,
  destination,
  { beforeReservation = null, afterReservation = null } = {},
) {
  function assertDirectoryIdentity(path, expected, options = {}) {
    const actual = directoryIdentity(path, options);
    if (
      actual.dev !== expected.dev ||
      actual.ino !== expected.ino ||
      actual.canonical !== expected.canonical
    ) {
      throw new Error("remediation reservation identity changed during publication");
    }
  }

  function copyTreeNoClobber(source, target, targetIdentity) {
    assertDirectoryIdentity(target, targetIdentity);
    for (const entry of readdirSync(source, { withFileTypes: true })) {
      assertDirectoryIdentity(target, targetIdentity);
      const sourceEntry = join(source, entry.name);
      const targetEntry = join(target, entry.name);
      if (entry.isDirectory()) {
        const mode = statSync(sourceEntry).mode & 0o777;
        mkdirSync(targetEntry, { mode });
        chmodSync(targetEntry, mode);
        const childIdentity = directoryIdentity(targetEntry);
        copyTreeNoClobber(sourceEntry, targetEntry, childIdentity);
        assertDirectoryIdentity(target, targetIdentity);
      } else if (entry.isFile()) {
        const mode = statSync(sourceEntry).mode & 0o777;
        const targetFile = openSync(
          targetEntry,
          constants.O_WRONLY |
            constants.O_CREAT |
            constants.O_EXCL |
            constants.O_NOFOLLOW,
          mode,
        );
        try {
          writeFileSync(targetFile, readFileSync(sourceEntry));
          fchmodSync(targetFile, mode);
        } finally {
          closeSync(targetFile);
        }
        assertDirectoryIdentity(target, targetIdentity);
      } else {
        throw new Error("unsupported staged remediation entry");
      }
    }
  }

  const parent = dirname(destination);
  const parentIdentity = directoryIdentity(parent, { requireTrustedParent: true });
  if (beforeReservation !== null) beforeReservation();
  assertDirectoryIdentity(parent, parentIdentity, { requireTrustedParent: true });
  // The destination itself is the exclusive reservation. `mkdir` fails if an
  // uncooperative writer wins after preflight, so publication never replaces
  // another directory. The marker makes every partial/crashed tree unknown to
  // inventory, and exclusive per-entry copies refuse races inside our claim.
  mkdirSync(destination, { mode: 0o700 });
  assertDirectoryIdentity(parent, parentIdentity, { requireTrustedParent: true });
  const destinationIdentity = directoryIdentity(destination, { requirePrivate: true });
  if (!isWithin(parentIdentity.canonical, destinationIdentity.canonical)) {
    throw new Error("remediation reservation escaped its verified parent");
  }
  const marker = join(destination, INCOMPLETE_REMEDIATION_MARKER);
  assertDirectoryIdentity(destination, destinationIdentity, { requirePrivate: true });
  writeFileSync(marker, "publication incomplete\n", { flag: "wx", mode: 0o600 });
  assertDirectoryIdentity(destination, destinationIdentity, { requirePrivate: true });
  if (afterReservation !== null) afterReservation();
  // Every fallible write is bracketed by a lexical, canonical, inode, and
  // owner-private-mode check. Node has no portable openat/dirfd-relative
  // creation API, so same-principal path replacement remains an operational
  // TOCTOU residual: untrusted job processes must not run concurrently as this
  // host principal while remediation is published.
  assertDirectoryIdentity(destination, destinationIdentity, { requirePrivate: true });
  copyTreeNoClobber(staging, destination, destinationIdentity);
  assertDirectoryIdentity(destination, destinationIdentity, { requirePrivate: true });
  unlinkSync(marker);
  assertDirectoryIdentity(destination, destinationIdentity, { requirePrivate: true });
  rmSync(staging, { recursive: true });
}

export function auditArtifactPaths(
  paths,
  { exactSecrets = [], copyTo = null, writeArtifact = writeFileSync } = {},
) {
  // Aikido 43678202: roots are operator-selected CLI inputs, not HTTP parameters.
  // Descendant symlinks are reported without reading them; copies quarantine them.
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
    const destinationParent = dirname(destination);
    if (!existsSync(destinationParent) || !lstatSync(destinationParent).isDirectory()) {
      throw new Error("--copy-to parent must already exist; no files were created");
    }
    // A shared writable parent lets another principal replace the reservation
    // entry without entering its 0700 directory. Reject it before even making
    // the private staging tree; operators can create an owned private parent.
    directoryIdentity(destinationParent, { requireTrustedParent: true });
    const rootNames = roots.map((root) => basename(root));
    if (new Set(rootNames).size !== rootNames.length) {
      throw new Error("multiple source roots share a basename; refusing an ambiguous copy");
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
  if (copyTo !== null && inspected.some((entry) => entry.remediated === null)) {
    throw new Error(
      "refusing remediation that cannot preserve non-secret JSON bytes or was not completely inspected",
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
      throw new Error("two source roots map to the same remediation destination");
    }
    let staging = null;
    try {
      // Build beside the destination. A write/chmod failure can leave only this
      // private staging tree, never a destination that looks complete.
      staging = mkdtempSync(join(dirname(destination), ".ge-remediation-"));
      for (const { entry, target } of planned) {
        const stagedTarget = join(staging, relative(destination, target));
        mkdirSync(dirname(stagedTarget), { recursive: true });
        writeArtifact(stagedTarget, entry.remediated);
        chmodSync(stagedTarget, statSync(entry.path).mode & 0o777);
      }
      publishRemediation(staging, destination);
      staging = null;
    } finally {
      if (staging !== null) rmSync(staging, { recursive: true, force: true });
    }
  }

  return {
    schemaVersion: 2,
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
        status,
        inspectionComplete,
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
        status,
        inspectionComplete,
        affected,
      }),
    ),
    cleanFiles: inspected.filter((entry) => entry.status === "clean").length,
    affectedFiles: inspected.filter((entry) => entry.affected === true).length,
    unknownFiles: inspected.filter((entry) => entry.status === "unknown").length,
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
