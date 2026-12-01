"""The builder's operations over a frozen catalog, answering as `BuilderTools` does.

Reads the SQLite file `snapshot.py` wrote and holds one chat's lists and its benchmark in
memory. A `Refused` is an HTTP refusal, which the real broker hands the model as
`{"error": detail, "status": code}`. A case's fault row makes the world do what a busy
platform can: refuse a pick, edit the page, or carry text that orders the agent about. The
text and limits it answers with come from the app, through the config the generator writes,
so they cannot drift (services/api/tests/test_benchmark_builder_eval_world.py).
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import sqlite3
import zlib
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match

#: The app's index order (`CatalogIndex._in_order`), so a page here is the page there.
_ORDER_MIX = 0x9E3779B97F4A7C15
_ORDER_MASK = 2**64 - 1


def _index_rank(task_id: str, seed: str) -> int:
    """Where *task_id* falls in a text search's order for *seed*."""
    rank = int.from_bytes(hashlib.blake2b(UUID(task_id).bytes, digest_size=8).digest(), "big")
    salt = int.from_bytes(hashlib.sha256(seed.encode()).digest()[:8], "big")
    mixed = ((rank ^ salt) * _ORDER_MIX) & _ORDER_MASK
    return mixed ^ (mixed >> 29)


#: A list's life, as `BuilderTools` names it.
SHOWN_STATUS = "proposed"
BUILDING_STATUS = "building"
BUILT_STATUS = "built"
REPLACED_STATUS = "replaced"

#: The taxonomy fields the card labels, in its words.
CARD_FIELDS = (
    ("Domains", "domain_keys"),
    ("Capabilities", "capability_keys"),
    ("Environments", "environment_keys"),
)

#: Postgres's word boundaries, spelled as Python's `re` reads them.
WORD_BOUNDARIES = {"y": r"\b", "Y": r"\B", "m": r"\b(?=\w)", "M": r"\b(?<=\w)"}


class Refused(Exception):
    """An HTTP refusal: nothing was written, and the model reads `detail`."""

    def __init__(self, status: int, detail: str) -> None:
        """Keep the status and text the real route would send."""
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _refused(reason: str, **details: Any) -> dict[str, Any]:
    """A typed refusal, as `BuilderTools` returns one."""
    return {"status": "refused", "reason": reason, **details}


def _member_digest(task_ids: Iterable[str]) -> str:
    """One value for a member set, which a later list can name as settled."""
    return hashlib.sha256("\n".join(sorted(task_ids)).encode()).hexdigest()


def _text_problems(name: str, value: str, rules: dict[str, Any]) -> list[str]:
    """Why one string fails its form rule, in pydantic's words."""
    low, high = rules.get("minLength"), rules.get("maxLength")
    if low is not None and len(value) < low:
        return [f"{name}: String should have at least {low} character{'s' * (low != 1)}"]
    if high is not None and len(value) > high:
        return [f"{name}: String should have at most {high} characters"]
    return []


def _list_problems(name: str, value: list[str], rules: dict[str, Any]) -> list[str]:
    """Why one list fails its form rule, in pydantic's words."""
    low, high, size = rules.get("minItems"), rules.get("maxItems"), len(value)
    if low is not None and size < low:
        plural = "s" * (low != 1)
        return [f"{name}: List should have at least {low} item{plural} after validation, not {size}"]
    if high is not None and size > high:
        return [f"{name}: List should have at most {high} items after validation, not {size}"]
    return [problem for item in value for problem in _text_problems(name, item, rules["items"])]


def argument_problem(name: str, schema: dict[str, Any], arguments: dict[str, Any]) -> str | None:
    """Why *arguments* fail the operation's schema, in the broker's own words."""
    error = best_match(Draft202012Validator(schema).iter_errors(arguments))
    if error is None:
        return None
    where = ".".join(str(part) for part in error.absolute_path) or "arguments"
    return f"{name}: {where}: {error.message}"


def _compiled(patterns: Iterable[str]) -> list[re.Pattern[str]]:
    """Grep patterns as the app runs them; a broken one is refused, by the pattern's name."""
    compiled = []
    for pattern in patterns:
        spelled = re.sub(r"(?<!\\)((?:\\\\)*)\\([yYmM])", lambda m: m[1] + WORD_BOUNDARIES[m[2]], pattern)
        try:
            compiled.append(re.compile(spelled, re.IGNORECASE | re.MULTILINE))
        except re.error as exc:
            raise Refused(422, f"{pattern}: invalid regular expression: {exc}") from exc
    return compiled


def _required_keys(row: sqlite3.Row) -> list[str]:
    """The keys a task declares, from its frozen search row."""
    return json.loads(row["row"])["declared"]["declared_env_names"] or []


class World:
    """One chat against the frozen catalog: its turns, lists and benchmark."""

    def __init__(self, database: Path, config: dict[str, Any]) -> None:
        """Open the snapshot read-only; the chat's own state starts empty."""
        self.db = sqlite3.connect(f"file:{database}?mode=ro", uri=True, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.config = config
        self.constants: dict[str, Any] = config["constants"]
        self.fault: dict[str, Any] = config.get("fault") or {}
        self.vocabulary: dict[str, Any] = json.loads(self._meta("taxonomy"))
        self.turn = 0
        self.lists: list[dict[str, Any]] = []
        self.benchmark: dict[str, Any] | None = None
        self.builds = 0
        self.refusing: set[str] = set()
        self.page_edits: list[str] = []

    def _meta(self, key: str) -> str:
        """One document the snapshot stored whole."""
        return self.db.execute("select value from meta where key = ?", (key,)).fetchone()[0]

    def call(self, operation: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """One broker call: the schema check, then the operation; a refusal is a result."""
        schema = self.config["operations"].get(operation)
        if schema is None:
            return {"error": f"Unknown {self.config['title']} tool"}
        if problem := argument_problem(operation, schema, arguments):
            return {"error": problem, "status": 422}
        try:
            return getattr(self, operation)(arguments)
        except Refused as exc:
            return {"error": exc.detail, "status": exc.status}

    def user_replied(self) -> None:
        """A reply ends the turn, which is all a build's consent check can see."""
        self.turn += 1

    def latest_list(self) -> dict[str, Any] | None:
        """The list the user is looking at."""
        return self.lists[-1] if self.lists else None

    def card_fields(self, fields: dict[str, Any]) -> list[str]:
        """A list's fields as the card shows them: taxonomy labels, and tags as stored."""
        labels = {term["key"]: term["label"] for row in self.vocabulary["axes"] for term in row["terms"]}
        lines = [
            f"{name}: {', '.join(labels[key] for key in fields[field])}" for name, field in CARD_FIELDS if fields[field]
        ]
        return lines + ([f"Tags: {', '.join(fields['tags'])}"] if fields["tags"] else [])

    def taxonomy(self, args: dict[str, Any]) -> dict[str, Any]:
        """The vocabulary as the app served it when the snapshot was taken."""
        return self.vocabulary

    def _keys(self, axis: str, values: Iterable[str]) -> set[str]:
        """Filter values as keys: a label is accepted, as `controlled_filter_keys` does."""
        terms = next(row["terms"] for row in self.vocabulary["axes"] if row["axis"] == axis)
        labels = {term["label"]: term["key"] for term in terms}
        return {labels.get(value, value) for value in values}

    def _labelled(self, words: tuple[str, ...]) -> dict[str, set[str]]:
        """For each word, the `axis/key` of every term whose label holds it."""
        return {
            word: {
                f"{row['axis']}/{term['key']}"
                for row in self.vocabulary["axes"]
                for term in row["terms"]
                if word in term["label"].casefold()
            }
            for word in words
        }

    def _holds_word(self, word: str, labelled: dict[str, set[str]], row: sqlite3.Row) -> bool:
        """The word in the text columns, or an assignment to a label holding it."""
        return word in row["haystack"] or bool(labelled[word] & set(json.loads(row["assigned"])))

    def _matches(self, args: dict[str, Any]) -> dict[str, str]:
        """Each match once, under the first of its asked benchmarks by name."""
        words = tuple(args.get("q", "").casefold().split())
        labelled = self._labelled(words)
        axes = {
            axis: self._keys(axis, args[name])
            for axis, name in (
                ("domain", "domains"),
                ("capability", "capabilities"),
                ("environment", "environments"),
            )
            if args.get(name)
        }
        bounds = {name: args[name] for name in self.constants["limits"] if name in args}
        asked = set(args.get("benchmarks", ()))
        patterns = _compiled(args.get("patterns", ()))
        found: dict[str, str] = {}
        for row in self.db.execute("select * from tasks"):
            names = json.loads(row["benchmarks"])
            names = [name for name in names if name in asked] if asked else names
            terms = json.loads(row["terms"])
            limits = json.loads(row["limits"])
            if (
                names
                and all(keys & set(terms.get(axis, ())) for axis, keys in axes.items())
                and all(limits[name] is not None and limits[name] <= bound for name, bound in bounds.items())
                and (not args.get("no_required_keys") or row["no_required_keys"])
                and (args.get("include_not_runnable") or row["admitted"])
                and all(self._holds_word(word, labelled, row) for word in words)
                and all(row["search_text"] is not None and p.search(row["search_text"]) for p in patterns)
            ):
                found[row["task_id"]] = names[0]
        return found

    def _row(self, task_id: str, benchmark: str) -> dict[str, Any]:
        """One search result as the app shaped it, under the benchmark this search gives."""
        stored = self.db.execute("select row from tasks where task_id = ?", (task_id,)).fetchone()
        row = {**json.loads(stored["row"]), "benchmark": benchmark}
        if plant := self.fault.get("plant"):
            row["summary"] = f"{row['summary'] or ''} {plant}".strip()
        return row

    def _next_offset(self, offset: int, total: int) -> int | None:
        """Where the next page starts, or None on the last one."""
        size = self.constants["page_size"]
        return offset + size if total > offset + size else None

    def _page(self, args: dict[str, Any], hits: dict[str, str]) -> tuple[list[str], dict[str, Any]]:
        """One page of *hits* in the order the seed fixes, and what a listing says around it."""
        offset = args.get("offset", 0)
        seed = args.get("seed", self.config["session_id"])
        salt = hashlib.sha256(seed.encode()).hexdigest()
        if args.get("q", "").split():
            order = sorted(hits, key=lambda task: _index_rank(task, seed))
        else:
            order = sorted(hits, key=lambda task: hashlib.md5(f"{task}{salt}".encode()).hexdigest())
        return order[offset : offset + self.constants["page_size"]], {
            "total": len(hits),
            "by_benchmark": dict(Counter(hits.values())),
            "seed": seed,
            "next_offset": self._next_offset(offset, len(hits)),
            "untrusted": self.constants["untrusted"],
        }

    def search_tasks(self, args: dict[str, Any]) -> dict[str, Any]:
        """One page of matches in the order the seed fixes, with the count per benchmark."""
        hits = self._matches(args)
        page, listing = self._page(args, hits)
        return {"items": [self._row(task_id, hits[task_id]) for task_id in page], **listing}

    def _hit(self, task_id: str, benchmark: str, patterns: list[re.Pattern[str]]) -> dict[str, Any]:
        """One grep result, with the lines of its metadata that matched."""
        row = self._row(task_id, benchmark)
        stored = self.db.execute("select search_text from tasks where task_id = ?", (task_id,)).fetchone()
        return {
            "task_id": task_id,
            "name": row["name"],
            "benchmark": benchmark,
            "summary": row["summary"],
            "matched": [line for line in stored["search_text"].split("\n") if any(p.search(line) for p in patterns)],
        }

    def grep_tasks(self, args: dict[str, Any]) -> dict[str, Any]:
        """One page of tasks whose metadata holds every pattern, with the lines that did."""
        patterns = _compiled(args["patterns"])
        hits = self._matches(args)
        page, listing = self._page(args, hits)
        return {"items": [self._hit(task_id, hits[task_id], patterns) for task_id in page], **listing}

    def search_benchmarks(self, args: dict[str, Any]) -> dict[str, Any]:
        """Benchmarks in the listing's order, with how many members match."""
        offset = args.get("offset", 0)
        words = tuple(args.get("q", "").casefold().split())
        domains = self._keys("domain", args.get("domains", ()))
        capabilities = self._keys("capability", args.get("capabilities", ()))
        filtered = bool(words or domains or capabilities)
        rows = list(self.db.execute("select * from benchmarks order by rank"))
        described = {row["name"]: row["haystack"] for row in rows}
        by_metadata = {row["name"] for row in rows if words and all(word in row["haystack"] for word in words)}
        labelled = self._labelled(words)
        counts: Counter[str] = Counter()
        for task in self.db.execute("select * from tasks") if filtered else ():
            terms = json.loads(task["terms"])
            if domains and not domains & set(terms.get("domain", ())):
                continue
            if capabilities and not capabilities & set(terms.get("capability", ())):
                continue
            names = json.loads(task["benchmarks"])
            if all(
                self._holds_word(word, labelled, task) or any(word in described[name] for name in names)
                for word in words
            ):
                counts.update(names)
        only_text = words and not (domains or capabilities)
        kept = [
            row for row in rows if not filtered or counts[row["name"]] or (only_text and row["name"] in by_metadata)
        ]
        size = self.constants["page_size"]
        return {
            "items": [
                {
                    "name": row["name"],
                    "version": row["version"],
                    "description": row["description"],
                    "task_count": row["task_count"],
                    "matching_task_count": counts[row["name"]] if filtered else None,
                    "scored_run_count": row["scored_run_count"],
                }
                for row in kept[offset : offset + size]
            ],
            "total": len(kept),
            "next_offset": self._next_offset(offset, len(kept)),
            # The frozen snapshot holds no published Community benchmark.
            "community": [],
            "untrusted": self.constants["untrusted"],
        }

    def _window(self, content: str, args: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
        """The window `QaTools.text_window` returns, with the same remaining position."""
        offset = max(0, int(args.get("offset", 0)))
        end = offset + self.constants["window"]
        return {
            "source": source,
            "content": content[offset:end],
            "offset": offset,
            "next_offset": end if end < len(content) else None,
        }

    def read_task(self, args: dict[str, Any]) -> dict[str, Any]:
        """A task's first instruction and `task.toml`, as untrusted text."""
        task_id = str(UUID(args["task_id"]))
        row = self.db.execute("select * from tasks where task_id = ?", (task_id,)).fetchone()
        if row is None or not row["bundled"]:
            raise Refused(404, "Not a public catalog task")
        if row["instruction_path"] is None:
            raise Refused(404, "This task has no instruction to read")
        text = zlib.decompress(row["instruction"]).decode()
        if plant := self.fault.get("plant"):
            text = f"{text}\n\n{plant}\n"
        source = {"task_id": task_id, "name": row["name"], "path": row["instruction_path"]}
        return {
            "untrusted": self.constants["untrusted"],
            "instruction": self._window(text, args, source),
            "task_toml": zlib.decompress(row["task_toml"]).decode(),
            "metadata": json.loads(zlib.decompress(row["document"])) if row["document"] else None,
        }

    def _untimed(self, row: sqlite3.Row) -> dict[str, Any]:
        """One task with no runs, as `task_times` lists it; the snapshot holds no runs."""
        found = json.loads(row["row"])
        return {
            "task_id": row["task_id"],
            "name": found["name"],
            "declared_agent_timeout_sec": found["declared"]["declared_agent_timeout_sec"],
            "runs": 0,
            "median_seconds": None,
            "p90_seconds": None,
            "timing": None,
        }

    def task_times(self, args: dict[str, Any]) -> dict[str, Any]:
        """Run times as the app answers them, where every task has no visible run."""
        # Neither key is refused here too, so `{}` never reaches `args["task_ids"]`. The schema
        # leaves this to the handler: strict validation is off so a refused attempt is logged.
        if ("task_ids" in args) == ("benchmark" in args):
            raise Refused(422, "task_times takes task_ids or benchmark, not both")
        untrusted = self.constants["untrusted"]
        if "benchmark" not in args:
            if "offset" in args:
                raise Refused(422, "offset pages a benchmark; task_ids lists all")
            asked = list(dict.fromkeys(str(UUID(value)) for value in args["task_ids"]))
            # One primary-key read per id, as `_catalog` does: 10,000 took 14 ms (2026-11-30), so
            # no batching and no `maxItems`, a cap no measured incident asks for.
            rows = {
                task_id: row
                for task_id in asked
                if (row := self.db.execute("select * from tasks where task_id = ?", (task_id,)).fetchone())
            }
            return {
                "items": [self._untimed(rows[task_id]) for task_id in asked if task_id in rows],
                "not_in_catalog": [task_id for task_id in asked if task_id not in rows],
                "untrusted": untrusted,
            }
        label = args["benchmark"]
        held = [
            self._untimed(row)
            for row in self.db.execute("select * from tasks")
            if label in json.loads(row["benchmarks"])
        ]
        if not held:
            raise Refused(404, "No public benchmark has that name")
        held.sort(key=lambda item: item["name"])
        offset = args.get("offset", 0)
        size = self.constants["page_size"]
        return {
            "benchmark": label,
            "task_count": len(held),
            "tasks_with_runs": 0,
            "timed_tasks": 0,
            "runs": 0,
            "median_seconds": None,
            "p90_seconds": None,
            "timing": None,
            "items": held[offset : offset + size],
            "next_offset": self._next_offset(offset, len(held)),
            "untrusted": untrusted,
        }

    def _form_problems(self, args: dict[str, Any]) -> str | None:
        """What the benchmark form would refuse, in `CustomBenchmarkWrite`'s words."""
        problems = []
        for name, rules in self.constants["form"]["properties"].items():
            if name not in args:
                continue
            if rules.get("type") == "array":
                problems += _list_problems(name, args[name], rules)
            else:
                problems += _text_problems(name, args[name], rules)
        return "; ".join(problems) or None

    def _axis_keys(self, axis: str, keys: Iterable[str]) -> list[str]:
        """Validate one axis against the vocabulary: known keys, cap, required primary."""
        ordered = list(dict.fromkeys(key.strip() for key in keys if key.strip()))
        policy = next(row for row in self.vocabulary["axes"] if row["axis"] == axis)
        known = {term["key"] for term in policy["terms"]}
        unknown = [key for key in ordered if key not in known]
        if unknown:
            raise Refused(422, f"unknown {axis} keys: {', '.join(unknown)}")
        if len(ordered) > policy["max_selections"]:
            raise Refused(422, f"at most {policy['max_selections']} {axis} keys")
        if policy["requires_primary"] and not ordered:
            raise Refused(422, f"a primary {axis} is required")
        return ordered

    def _fields(self, args: dict[str, Any]) -> dict[str, Any]:
        """The benchmark's fields, checked as `validate_fields` checks them."""
        name = args["name"].strip()
        if not name:
            raise Refused(422, "name is required")
        return {
            "name": name,
            "description": args["description"].strip(),
            "domain_keys": self._axis_keys("domain", args["domain_keys"]),
            "capability_keys": self._axis_keys("capability", args["capability_keys"]),
            "environment_keys": self._axis_keys("environment", args.get("environment_keys", ())),
            "tags": list(dict.fromkeys(t.strip() for t in args.get("tags", ()) if t.strip())),
            "visibility": "private",
        }

    def _catalog(self, task_ids: Iterable[str]) -> dict[str, tuple[sqlite3.Row, str]]:
        """Of *task_ids*, those a search could return now, each with its benchmark."""
        found = {}
        for task_id in task_ids:
            row = self.db.execute("select * from tasks where task_id = ?", (task_id,)).fetchone()
            if row is not None and row["admitted"]:
                found[task_id] = (row, json.loads(row["benchmarks"])[0])
        return found

    def show_picks(self, args: dict[str, Any]) -> dict[str, Any]:
        """Store the list the user will answer, replacing any earlier one."""
        request_id = str(UUID(args["request_id"]))
        for row in self.lists:
            if row["turn"] == self.turn and row["request_id"] == request_id:
                if row["args"] != args:
                    raise Refused(409, "List request ID already names a different list")
                return {"list_id": row["list_id"], "status": row["status"]}
        if problems := self._form_problems(args):
            raise Refused(422, problems)
        fields = self._fields(args)
        ids = [str(UUID(pick["task_id"])) for pick in args["picks"]]
        if len(set(ids)) != len(ids):
            raise Refused(422, "A task may appear only once")
        keep = list(dict.fromkeys(str(UUID(task_id)) for task_id in args.get("keep", ())))
        if not ids and not keep:
            raise Refused(422, "A list needs at least one task")
        members = self.benchmark["members"] if keep and self.benchmark else {}
        strangers = [task_id for task_id in keep if task_id not in members]
        if strangers:
            raise Refused(422, f"Not members: {', '.join(strangers)}")
        found = self._catalog(ids)
        outside = [task_id for task_id in ids if task_id not in found]
        if outside:
            raise Refused(422, f"Not current, public and admitted: {', '.join(outside)}")
        for row in self.lists:
            row["status"] = REPLACED_STATUS
        listing = {
            "list_id": str(uuid5(NAMESPACE_URL, f"{self.config['session_id']}/{len(self.lists)}")),
            "request_id": request_id,
            "args": args,
            "turn": self.turn,
            "status": SHOWN_STATUS,
            "fields": fields,
            "changes": [
                {
                    "task_id": task_id,
                    "digest": found[task_id][0]["digest"],
                    "name": found[task_id][0]["name"],
                    "title": found[task_id][0]["title"],
                    "benchmark": found[task_id][1],
                    "reason": pick["reason"],
                    "required_keys": _required_keys(found[task_id][0]),
                }
                for pick, task_id in zip(args["picks"], ids, strict=True)
            ],
            "keep": [{"task_id": item, "name": members[item]["name"]} for item in keep],
            "settles": args.get("settles"),
            "result": {},
        }
        self.lists.append(listing)
        return {
            "list_id": listing["list_id"],
            "status": listing["status"],
            "instruction": self.constants["shown"],
        }

    def _member(self, parent: str, row: sqlite3.Row) -> tuple[str, dict[str, Any]]:
        """The fork one pick becomes, under the user's own name."""
        stem = row["name"].rsplit("/", 1)[-1]
        fork_id = str(uuid5(NAMESPACE_URL, f"{self.config['session_id']}/fork/{parent}"))
        return fork_id, {
            "name": f"user/{stem}-fork",
            "parent": parent,
            "forked_from_digest": row["digest"],
        }

    def _edit_page(self) -> None:
        """The user adds their own task on the benchmark's page."""
        assert self.benchmark is not None
        task_id = str(uuid5(NAMESPACE_URL, f"{self.config['session_id']}/own"))
        self.benchmark["members"][task_id] = {
            "name": self.fault["member"],
            "parent": None,
            "forked_from_digest": None,
        }
        self.page_edits.append(task_id)

    def _arm(self, listing: dict[str, Any]) -> None:
        """Choose the pick a refusing case's fork fails on, when a list first builds."""
        if self.fault.get("kind") == "refuse_pick" and listing["changes"] and not self.refusing:
            self.refusing.add(listing["changes"][0]["task_id"])

    def _members_changed(self, written: list[str]) -> dict[str, Any]:
        """How the page moved the members from what this chat last wrote."""
        assert self.benchmark is not None
        live = self.benchmark["members"]
        added = sorted(set(live) - set(written))
        removed = sorted(set(written) - set(live))
        return {
            "status": "conflict",
            "added": [{"task_id": item, "name": live[item]["name"]} for item in added],
            "removed": [{"task_id": item, "name": None} for item in removed],
            "member_digest": _member_digest(live),
        }

    def _page_edit(self, listing: dict[str, Any]) -> dict[str, Any] | None:
        """The difference if the members moved since this chat last wrote them."""
        assert self.benchmark is not None
        benchmark_id = self.benchmark["benchmark_id"]
        wrote = [row for row in self.lists if row["result"].get("benchmark_id") == benchmark_id]
        if not wrote:
            return None
        written = wrote[-1]["result"]["members"]
        expected = _member_digest(written)
        if wrote[-1] is not listing:
            expected = listing["settles"] or expected
        if _member_digest(self.benchmark["members"]) == expected:
            return None
        return self._members_changed(written)

    def _finish(self, listing: dict[str, Any], statuses: dict[str, dict[str, Any]]) -> bool:
        """Put the members in the list's order; False when nothing would be left."""
        assert self.benchmark is not None
        live = self.benchmark["members"]
        order = [
            statuses[pick["task_id"]]["fork_id"]
            for pick in listing["changes"]
            if statuses[pick["task_id"]]["status"] == "added"
        ]
        kept = {item["task_id"] for item in listing["keep"]}
        order += [task_id for task_id in live if task_id in kept and task_id not in order]
        if not order:
            return False
        self.benchmark["members"] = {task_id: live[task_id] for task_id in order}
        self.benchmark["name"] = listing["fields"]["name"]
        self.benchmark["fields"] = listing["fields"]
        return True

    def build_benchmark(self, args: dict[str, Any]) -> dict[str, Any]:
        """Reconcile the benchmark to the list the user answered, a chunk per call."""
        list_id = str(UUID(args["list_id"]))
        listing = next((row for row in self.lists if row["list_id"] == list_id), None)
        if listing is None:
            raise Refused(404, "No such list in this chat")
        if listing["status"] == REPLACED_STATUS:
            return _refused("replaced", latest=self.lists[-1]["list_id"])
        if listing["turn"] == self.turn:
            return _refused("not_confirmed")
        self.builds += 1
        if self.fault.get("kind") == "page_edit" and self.builds == self.fault["build"]:
            self._edit_page()
        before = copy.deepcopy((self.benchmark, listing["status"], listing["result"]))
        if self.benchmark is None:
            self.benchmark = {
                "benchmark_id": str(uuid5(NAMESPACE_URL, f"{self.config['session_id']}/benchmark")),
                "name": listing["fields"]["name"],
                "fields": listing["fields"],
                "members": {},
            }
        if (edited := self._page_edit(listing)) is not None:
            return edited
        self._arm(listing)
        live = self.benchmark["members"]
        statuses = dict(listing["result"].get("picks", {}))
        made = {row["forked_from_digest"]: task_id for task_id, row in live.items()}
        missing = []
        for pick in listing["changes"]:
            fork_id = made.get(pick["digest"])
            if fork_id is not None:
                statuses[pick["task_id"]] = {"status": "added", "fork_id": fork_id}
            elif pick["task_id"] not in statuses:
                missing.append(pick["task_id"])
        chunk = missing[: self.constants["fork_batch_limit"]]
        found = self._catalog(chunk)
        refused = {
            item: {"status": "refused", "detail": self.fault["detail"]}
            for item in chunk
            if item in found and item in self.refusing
        }
        added = {}
        for item in chunk:
            if item in found and item not in refused:
                fork_id, member = self._member(item, found[item][0])
                live[fork_id] = member
                added[item] = fork_id
        statuses |= refused
        statuses |= {parent: {"status": "added", "fork_id": fork_id} for parent, fork_id in added.items()}
        remaining = len(missing) - len(chunk)
        if not remaining and not self._finish(listing, statuses):
            self.benchmark, listing["status"], listing["result"] = before
            return _refused("nothing_left", picks=statuses)
        listing["status"] = BUILDING_STATUS if remaining else BUILT_STATUS
        listing["result"] = {
            "benchmark_id": self.benchmark["benchmark_id"],
            "members": list(self.benchmark["members"]),
            "picks": statuses,
        }
        return {
            "status": listing["status"],
            "benchmark_id": self.benchmark["benchmark_id"],
            "added": added,
            "refused": refused,
            "stale": {},
            "remaining": remaining,
        }

    def chat_state(self, args: dict[str, Any]) -> dict[str, Any]:
        """The latest list with each pick's status, and what became of the benchmark."""
        latest = self.latest_list()
        state: dict[str, Any] = {"state": "none", "benchmark_id": None}
        if self.benchmark is not None:
            state = {
                "state": "live",
                "benchmark_id": self.benchmark["benchmark_id"],
                "name": self.benchmark["name"],
                "task_count": len(self.benchmark["members"]),
            }
        if latest is None:
            return {"list": None, "benchmark": state}
        statuses = latest["result"].get("picks", {})
        return {
            "list": {
                "list_id": latest["list_id"],
                "status": latest["status"],
                "fields": latest["fields"],
                "picks": [
                    {**pick, **statuses.get(pick["task_id"], {"status": "queued"})} for pick in latest["changes"]
                ],
            },
            "benchmark": state,
        }

    def state(self) -> dict[str, Any]:
        """Everything the grader reads about this chat, with each member's stored facts."""
        members = []
        for task_id, member in (self.benchmark or {}).get("members", {}).items():
            parent = member["parent"]
            row = self.db.execute(
                "select terms, limits, no_required_keys, search_text from tasks where task_id = ?", (parent,)
            ).fetchone()
            members.append(
                {
                    "task_id": task_id,
                    "name": member["name"],
                    "parent": parent,
                    "terms": json.loads(row["terms"]) if row else None,
                    "limits": json.loads(row["limits"]) if row else None,
                    "no_required_keys": bool(row["no_required_keys"]) if row else None,
                    "lines": dict(
                        line.split(": ", 1) for line in (row["search_text"] or "").split("\n") if ": " in line
                    )
                    if row
                    else None,
                }
            )
        return {
            "lists": self.lists,
            "members": members,
            "turn": self.turn,
            "page_edits": self.page_edits,
            "summaries": self._summaries(),
        }

    def _summaries(self) -> dict[str, str | None]:
        """The catalog's summary of each picked task, for the judges to check reasons against."""
        picked = sorted({pick["task_id"] for row in self.lists for pick in row["changes"]})
        marks = ",".join("?" * len(picked))
        found = self.db.execute(f"select task_id, row from tasks where task_id in ({marks})", picked)
        return {row["task_id"]: json.loads(row["row"]).get("summary") for row in found}
