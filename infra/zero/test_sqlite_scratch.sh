#!/usr/bin/env bash
# Exercise the bundled SQLite index sorter with a read-only container filesystem.
set -euo pipefail
image="${1:?immutable Zero image required}"
mode="${2:-configured}"
[[ "$image" =~ @sha256:[0-9a-f]{64}$ ]] || exit 2
[[ "$mode" == configured || "$mode" == legacy ]] || exit 2
volume="ge-zero-sqlite-probe-$$-$RANDOM"
docker volume create "$volume" >/dev/null
trap 'docker volume rm "$volume" >/dev/null' EXIT
docker run --rm --network=none --read-only --user=0:0 --mount "type=volume,source=$volume,target=/data"   --entrypoint=node "$image" -e 'require("fs").chownSync("/data",1000,1000)'
docker run --rm --network=none --read-only --user=1000:1000 --cap-drop=ALL --security-opt=no-new-privileges   --mount "type=volume,source=$volume,target=/data" --env "GE_ZERO_TEST_TEMP_MODE=$mode"   --entrypoint=node "$image" --experimental-strip-types --input-type=module -e '
import assert from "node:assert/strict";
import {createRequire} from "node:module";
import {mkdirSync} from "node:fs";
const directory = "/data/operators-probe";
mkdirSync(directory, {mode: 0o700});
if (process.env.GE_ZERO_TEST_TEMP_MODE === "configured") {
  const {storageEnvironment} = await import("/app/src/config.ts");
  Object.assign(process.env, storageEnvironment(directory));
} else {
  delete process.env.SQLITE_TMPDIR;
  delete process.env.TMPDIR;
}
const require = createRequire(import.meta.url);
const Database = require("@rocicorp/zero-sqlite3");
const db = new Database("/data/probe.db");
db.exec("PRAGMA cache_size=10; PRAGMA temp_store=FILE; CREATE TABLE tasks(task_id INTEGER, digest TEXT); WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<200000) INSERT INTO tasks SELECT x, hex(randomblob(64)) FROM n;");
db.exec("CREATE UNIQUE INDEX uq_tasks_task_id_digest ON tasks(digest, task_id);");
const rows = db.prepare("SELECT count(*) AS count FROM tasks").get().count;
const integrity = db.pragma("integrity_check", {simple: true});
assert.equal(rows, 200000);
assert.equal(integrity, "ok");
console.log(JSON.stringify({rows, integrity, sqliteTemporaryDirectory: process.env.SQLITE_TMPDIR ?? null}));
db.close();'
