"""The build spec: a task's image requirement as data, and its content address.

A contributor picks MCP servers from a selector or points at a GitHub repo
(R4, R28). Nothing turned that selection into a runnable container -- the only
path to an agent image was the one apex took, where a human wrote a Dockerfile,
baked eleven MCP servers in, and shipped 5.42 GB of image whose `apex-mcp` is a
single bash `case` statement in a base layer. This module is the other half of
making the build a *function of the selection*: it turns a selection into a
normalized record and gives that record an address.

---

**Why the address matters more than the record.** Without content addressing,
image count grows with task count -- the same mistake ticket 005 found one layer
down, where 480 tasks stored 169.5 GB of logical content because nothing
expressed that they shared it. Two contributors selecting the same three MCPs
must get the same image, and the second build must be a cache hit rather than a
rebuild. So the spec is digested and the digest is the tag.

**The canonical serialization, exactly.** RFC 8785-shaped JSON: keys sorted at
every level, `(",", ":")` separators, no insignificant whitespace, UTF-8, and no
floats anywhere in the preimage (there are none -- every value is a string, a
bool, or a list of those). Then `sha256`, rendered `sha256:<hex>` like every
other digest in the schema.

The ticket says to reuse the bundle digest's canonicalization discipline rather
than invent a second one, and that needs a correction worth writing down:
`harbor_content_digest` is a *file-tree* manifest hash (`relpath\\0filesha\\n`
per file, sorted), not a record canonicalizer. There was nothing to reuse for a
record. What is reused is the *discipline* -- sort, delimit unambiguously, hash
the bytes, render `sha256:` -- and `directory_digest` below is the file-tree
half, deliberately written to the same rule so a component's content pin and a
bundle's content pin mean the same kind of thing.

**Two normalizations that are load-bearing, not cosmetic.** The MCP list is
sorted by name and the system-package list is sorted and de-duplicated. A
selection is a *set*: picking `clock` then `notes` in a workbench must produce
the same image as picking `notes` then `clock`, or the cache is keyed on click
order. Sorting is also what makes the generated Dockerfile's layer order
deterministic, which is what makes the layers cacheable at all.

**What is in the preimage per MCP: the pin, never the resolved descriptor.** A
catalog component contributes its content digest; a git component contributes
`repo` + `commit` + `subdir`. Both determine the content completely, and
neither requires fetching anything -- which is what lets a cache lookup answer
`ge-composed:<tag> already exists` without a clone or a network call. Putting
the descriptor's `run`/`env`/`roots` in the preimage as well would be redundant
for the first case and would force a clone for the second.

**The base is pinned by digest.** `base = "ge-minimal:0.1.0"` is a mutable tag,
and a spec digest that did not cover the base bytes would be a cache key that
lies: rebuild the base, change nothing in the spec, and the same digest would
name different images. So the resolved base digest goes in the preimage, and
the consequence is accepted deliberately -- every base rebuild invalidates every
composed image. That is the correct answer and it is the expensive one; the
alternative is exactly the mutable-tag failure SPEC 5.3e exists to prevent, one
layer up.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from ge_core.file_digest import sha256_file
from ge_core.models.catalog import McpSourceKind

#: Bumped when the *meaning* of the preimage changes -- a field added, removed,
#: or normalized differently. It is part of the preimage, so a bump changes
#: every digest, which is the point: a spec digested under different rules is
#: not the same spec and must not collide in the cache.
SPEC_SCHEMA = "ge.image-build-spec/1"

#: Every composed image lands in this repository, distinguished only by tag.
#: One repository rather than one per contributor because the tag is a content
#: address: two contributors who select the same MCPs *should* collide, and
#: giving them separate namespaces would build the same bytes twice.
COMPOSED_REPOSITORY = "ge-composed"

#: How much of the spec digest becomes the tag. A docker tag is limited to 128
#: characters and must start alphanumerically, so the full 64 hex characters
#: would fit -- 32 is chosen for legibility in `docker images` output. The full
#: digest is stored in its own column and lookups go through that; the tag is
#: never parsed back into a digest, because changing this number would then
#: break every lookup silently.
TAG_HEX_LENGTH = 32

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
#: A POSIX shell name: an env file is sourced, so a key is shell syntax.
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: Deliberately strict. These strings are interpolated into a generated
#: Dockerfile's `apt-get install` line, so anything that is not a package name
#: is either a mistake or an injection, and neither should reach a shell.
_PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9+._-]*$")

#: Names a component tree never contributes to its own content digest, because
#: they are artifacts of working on it rather than part of it. A `__pycache__`
#: written by running the server once would otherwise change the component's
#: pin and rebuild the image.
_IGNORED_TREE_NAMES = frozenset({".git", "__pycache__", ".DS_Store", ".pytest_cache"})


class SpecError(ValueError):
    """The spec, or a component it names, is not usable.

    Every instance of this is raised *before* anything is built. "A spec naming
    an unknown MCP fails before any build starts" is an acceptance criterion,
    and the way to keep it true as the module grows is that resolution has no
    side effects at all: it reads files, it validates, it returns a value.
    """


# ---------------------------------------------------------------------------
# canonicalization
# ---------------------------------------------------------------------------


def canonical_json(value: Any) -> bytes:
    """Serialize *value* to the one byte string its content maps to.

    `sort_keys` at every level is what makes "identical specs in different field
    order produce the same digest" true by construction rather than by the
    caller remembering. `ensure_ascii=False` with an explicit UTF-8 encode
    keeps a non-ASCII component name hashing as its own bytes rather than as
    `\\uXXXX` escapes, which is RFC 8785's rule and the one that survives a
    round trip through another language.
    """
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def directory_digest(root: Path) -> str:
    """`sha256:<hex>` over a directory tree's content, path-order independent.

    The same rule as `bundles.harbor_content_digest`: a manifest of
    `relpath\\0filesha\\n` lines over files sorted by POSIX relative path. It is
    written here rather than imported because that function is about *bundles*
    -- it knows `task.toml`, `environment/`, and `.gitignore` -- and a component
    tree is neither. What is shared is the rule, which is the part that has to
    agree.

    The executable bit is folded in, because whether `run` is executable is
    part of what the component *is*: a tree that differs only in that bit
    produces an image that either works or does not.
    """
    root = Path(root).resolve()
    if not root.is_dir():
        raise SpecError(f"not a directory: {root}")

    files = sorted(
        (
            path
            for path in root.rglob("*")
            if path.is_file()
            and not any(part in _IGNORED_TREE_NAMES for part in path.parts)
        ),
        key=lambda p: p.relative_to(root).as_posix(),
    )

    outer = hashlib.sha256()
    for path in files:
        inner = sha256_file(path)[0]
        mode = "x" if path.stat().st_mode & 0o111 else "-"
        relative = path.relative_to(root).as_posix()
        outer.update(f"{relative}\0{mode}\0{inner}\n".encode())
    return f"sha256:{outer.hexdigest()}"


# ---------------------------------------------------------------------------
# the record
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class McpSource:
    """Where one MCP component's bytes come from, pinned.

    Both kinds pin completely and neither pin requires fetching: that is what
    lets `compose` answer "already built" from the tag alone.
    """

    kind: McpSourceKind
    #: CATALOG: repo-relative directory, and the digest of its tree.
    path: str | None = None
    content_digest: str | None = None
    #: GIT: the clone, the commit, and the subdirectory inside it.
    repo: str | None = None
    commit: str | None = None
    subdir: str | None = None

    def preimage(self) -> dict[str, Any]:
        """The part of this source that determines the built bytes.

        **`path` is deliberately absent.** It is where the component was read
        from on one machine, and the content digest beside it already says what
        was read. Hashing the path would key the cache on the checkout location,
        so the same selection resolved from `/Users/a/repo` and from
        `/srv/build/repo` would build the same bytes twice -- exactly the
        failure content addressing exists to prevent. It is kept on the record
        and in the row as provenance, which is a different job.
        """
        if self.kind is McpSourceKind.CATALOG:
            return {
                "kind": self.kind.value,
                "content_digest": self.content_digest,
            }
        return {
            "kind": self.kind.value,
            "repo": self.repo,
            "commit": self.commit,
            "subdir": self.subdir or "",
        }


@dataclass(frozen=True, slots=True)
class ResolvedMcp:
    """One MCP server, resolved from its descriptor and ready to become a layer.

    `run`, `env`, `roots`, and `install` are what the Dockerfile renders; they
    are deliberately *not* in the digest preimage (see the module docstring).
    """

    name: str
    version: str
    source: McpSource
    run: str
    env: tuple[tuple[str, str], ...] = ()
    roots: tuple[str, ...] = ()
    system_packages: tuple[str, ...] = ()
    install: tuple[str, ...] = ()
    #: The directory whose contents become `/opt/ge/mcp/<name>/`. None for a
    #: git source until it has been fetched.
    local_dir: Path | None = None

    def preimage(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "source": self.source.preimage(),
            "version": self.version,
        }


@dataclass(frozen=True, slots=True)
class BuildSpec:
    """A normalized, resolved image requirement, and its content address."""

    base_reference: str
    base_digest: str
    mcps: tuple[ResolvedMcp, ...]
    system_packages: tuple[str, ...]

    def preimage(self) -> dict[str, Any]:
        """Exactly what gets hashed. Written out rather than derived from the
        dataclass, so adding a field is a deliberate act that has to say
        whether it changes the identity of a build."""
        return {
            "base": {"digest": self.base_digest, "reference": self.base_reference},
            "mcps": [mcp.preimage() for mcp in self.mcps],
            "schema": SPEC_SCHEMA,
            "system_packages": list(self.system_packages),
        }

    @property
    def canonical_bytes(self) -> bytes:
        return canonical_json(self.preimage())

    @property
    def digest(self) -> str:
        return f"sha256:{hashlib.sha256(self.canonical_bytes).hexdigest()}"

    @property
    def tag(self) -> str:
        """The image reference this spec builds to. A pure function of the
        digest, which is what makes "build it again" and "look it up" the same
        operation."""
        hex_digest = self.digest.split(":", 1)[1]
        return f"{COMPOSED_REPOSITORY}:{hex_digest[:TAG_HEX_LENGTH]}"

    @property
    def mcp_names(self) -> tuple[str, ...]:
        return tuple(mcp.name for mcp in self.mcps)


# ---------------------------------------------------------------------------
# resolution
# ---------------------------------------------------------------------------


def _require_str(table: dict[str, Any], key: str, where: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SpecError(f"{where}: `{key}` is required and must be a string")
    return value.strip()


def _string_list(table: dict[str, Any], key: str, where: str) -> tuple[str, ...]:
    value = table.get(key, [])
    if isinstance(value, str) or not isinstance(value, list):
        raise SpecError(f"{where}: `{key}` must be a list of strings")
    out = []
    for item in value:
        if not isinstance(item, str):
            raise SpecError(f"{where}: `{key}` must be a list of strings")
        item = item.strip()
        if item:
            out.append(item)
    return tuple(out)


def _validate_packages(packages: tuple[str, ...], where: str) -> None:
    for package in packages:
        if not _PACKAGE_RE.match(package):
            raise SpecError(
                f"{where}: {package!r} is not a package name. These are "
                "interpolated into a generated `apt-get install` line, so "
                "anything else is either a typo or an injection."
            )


def load_component(directory: Path) -> dict[str, Any]:
    """Read one MCP component's descriptor.

    The descriptor is `component.toml` inside the component's own directory --
    inside it, so a git-sourced component carries its own build recipe at the
    pinned commit rather than needing a parallel record on our side. R28 says
    the contributor gives us a repo and we build it; this is the file that
    tells us how, and it travels with the thing it describes.
    """
    path = Path(directory) / "component.toml"
    if not path.is_file():
        raise SpecError(
            f"{directory} has no component.toml, so nothing says how to build "
            "it. A component declares `name`, `version`, and `run`; see "
            "catalog/mcp/clock/component.toml."
        )
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise SpecError(f"{path} is not valid TOML: {exc}") from exc


def _resolve_descriptor(
    directory: Path,
    source: McpSource,
    *,
    declared_name: str,
    declared_version: str | None,
) -> ResolvedMcp:
    document = load_component(directory)
    where = str(directory / "component.toml")

    name = _require_str(document, "name", where)
    if not _NAME_RE.match(name):
        raise SpecError(
            f"{where}: {name!r} is not a usable server name. It becomes a "
            "directory under /opt/ge/mcp and the token in `mcp <name>`, so it "
            "is lowercase alphanumerics, `-`, and `_`."
        )
    if name != declared_name:
        raise SpecError(
            f"the spec asks for MCP {declared_name!r} but {where} declares "
            f"{name!r}. One of the two is wrong and guessing which is not "
            "something a build should do."
        )
    version = _require_str(document, "version", where)
    if declared_version is not None and declared_version != version:
        raise SpecError(
            f"the spec pins {declared_name} at version {declared_version!r} "
            f"but {where} is version {version!r}."
        )

    env_table = document.get("env", {})
    if not isinstance(env_table, dict):
        raise SpecError(f'{where}: `env` must be a table of KEY = "value"')
    for key in env_table:
        if not _ENV_KEY_RE.fullmatch(str(key)):
            raise SpecError(
                f"{where}: env key {key!r} is not a shell identifier; the env "
                "file is sourced, so anything else is an injection."
            )
    env = tuple(sorted((str(k), str(v)) for k, v in env_table.items()))

    roots = _string_list(document, "roots", where)
    for root in roots:
        if not root.startswith("/"):
            raise SpecError(
                f"{where}: state root {root!r} is not absolute. `ge-roots` "
                "keeps only absolute paths, so a relative one would be "
                "silently dropped and its data would never reach `collect`."
            )

    packages = tuple(sorted(set(_string_list(document, "system_packages", where))))
    _validate_packages(packages, where)

    return ResolvedMcp(
        name=name,
        version=version,
        source=source,
        run=_require_str(document, "run", where),
        env=env,
        roots=roots,
        system_packages=packages,
        install=_string_list(document, "install", where),
        local_dir=Path(directory),
    )


def resolve_catalog_component(
    name: str,
    *,
    catalog_root: Path,
    version: str | None = None,
) -> ResolvedMcp:
    """Resolve one MCP the contributor picked from the selector (R4).

    The catalog is a directory of component trees rather than a database table,
    and that is the deliberate answer to "where do MCP components come from"
    when the honest state of the world is that no registry row has ever been
    published. A directory is reviewable in a pull request, pinnable by content
    digest, and identical in shape to what a git-sourced component looks like
    once cloned -- one descriptor format serving the selector path and the
    GitHub-address path, which is what keeps the builder from growing two.
    """
    directory = Path(catalog_root) / name
    if not directory.is_dir():
        available = (
            sorted(p.name for p in Path(catalog_root).iterdir() if p.is_dir())
            if Path(catalog_root).is_dir()
            else []
        )
        raise SpecError(
            f"unknown MCP {name!r}: nothing at {directory}. "
            + (
                f"Available: {', '.join(available)}."
                if available
                else f"The catalog at {catalog_root} is empty."
            )
        )
    source = McpSource(
        kind=McpSourceKind.CATALOG,
        path=directory.as_posix(),
        content_digest=directory_digest(directory),
    )
    return _resolve_descriptor(
        directory, source, declared_name=name, declared_version=version
    )


def git_subdir(value: str, where: str) -> str | None:
    """Require a canonical relative POSIX directory inside the checkout."""
    if not value:
        return None
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or str(path) != value
        or "\\" in value
        or "\x00" in value
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise SpecError(
            f"{where}: `subdir` must be a relative path inside the checkout, "
            f"not {value!r}."
        )
    return value


def parse_git_entry(entry: dict[str, Any], where: str) -> McpSource:
    """Validate the GitHub-address half of R4/R28 without fetching anything.

    A 40-hex commit is required rather than a branch, and that is the whole
    protocol in one rule: a branch is a moving target, so a spec pinned to one
    would produce different bytes under the same digest -- the mutable-tag
    failure again, now at the source layer.
    """
    repo = _require_str(entry, "repo", where)
    if repo.startswith("-"):
        raise SpecError(
            f"{where}: `repo` {repo!r} starts with '-', which git reads as an "
            "option rather than a URL."
        )
    commit = _require_str(entry, "commit", where)
    if not _COMMIT_RE.match(commit):
        raise SpecError(
            f"{where}: `commit` must be a full 40-character SHA, not "
            f"{commit!r}. A branch or a short SHA is not a pin, and a spec "
            "digest over an unpinned source is a cache key that lies."
        )
    subdir = entry.get("subdir")
    if subdir is not None and not isinstance(subdir, str):
        raise SpecError(f"{where}: `subdir` must be a string")
    return McpSource(
        kind=McpSourceKind.GIT,
        repo=repo,
        commit=commit,
        subdir=git_subdir(subdir or "", where),
    )


def load_spec_document(path: Path) -> dict[str, Any]:
    """Read a spec file. TOML, matching `task.toml` and `dataset.toml`."""
    path = Path(path)
    if not path.is_file():
        raise SpecError(f"no build spec at {path}")
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise SpecError(f"{path} is not valid TOML: {exc}") from exc


def resolve_spec(
    document: dict[str, Any],
    *,
    catalog_root: Path,
    base_digest: str,
    git_resolver: Any | None = None,
    where: str = "<spec>",
) -> BuildSpec:
    """Turn a spec document into a resolved, addressable `BuildSpec`.

    Every failure here happens before a build starts, and every unresolved MCP
    is reported in one message rather than one per run: a contributor who typed
    two names wrong should learn both the first time.

    *git_resolver*, when given, is called as `resolver(source) -> Path` for each
    git-sourced MCP and must return a checkout of the pinned commit. It is a
    parameter rather than an import so resolution stays free of network and
    subprocess concerns -- `compose` supplies the real one, and the tests
    supply a local checkout.
    """
    base_reference = _require_str(document, "base", where)
    declared_base_digest = document.get("base_digest")
    if declared_base_digest is not None:
        if not isinstance(declared_base_digest, str):
            raise SpecError(f"{where}: `base_digest` must be a string")
        if declared_base_digest != base_digest:
            raise SpecError(
                f"{where} pins base {base_reference} at {declared_base_digest} "
                f"but it currently resolves to {base_digest}. The tag moved "
                "under the spec; rebuild against the pin or update it "
                "deliberately."
            )

    entries = document.get("mcp", [])
    if not isinstance(entries, list):
        raise SpecError(f"{where}: `[[mcp]]` must be an array of tables")

    resolved: list[ResolvedMcp] = []
    problems: list[str] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        location = f"{where} [[mcp]] #{index + 1}"
        if not isinstance(entry, dict):
            problems.append(f"{location}: not a table")
            continue
        try:
            name = _require_str(entry, "name", location)
            if name in seen:
                raise SpecError(
                    f"{location}: {name!r} is selected twice. One name is one "
                    "directory under /opt/ge/mcp, so the second would "
                    "overwrite the first."
                )
            seen.add(name)
            version = entry.get("version")
            if version is not None and not isinstance(version, str):
                raise SpecError(f"{location}: `version` must be a string")

            if "repo" in entry:
                source = parse_git_entry(entry, location)
                if git_resolver is None:
                    raise SpecError(
                        f"{location}: {name!r} is sourced from git and this "
                        "resolution has no fetcher, so its descriptor cannot "
                        "be read."
                    )
                checkout = Path(git_resolver(source))
                resolved.append(
                    _resolve_descriptor(
                        checkout,
                        source,
                        declared_name=name,
                        declared_version=version,
                    )
                )
            else:
                resolved.append(
                    resolve_catalog_component(
                        name, catalog_root=catalog_root, version=version
                    )
                )
        except SpecError as exc:
            problems.append(str(exc))

    if problems:
        raise SpecError(
            f"{len(problems)} of {len(entries)} selected MCP server(s) could "
            "not be resolved, so nothing was built:\n  - " + "\n  - ".join(problems)
        )

    declared_packages = tuple(_string_list(document, "system_packages", where))
    _validate_packages(declared_packages, where)
    # Union rather than per-layer, and the trade is stated rather than hidden:
    # one `apt-get` layer before any MCP layer keeps the Dockerfile
    # deterministic and small, at the cost that adding a fourth MCP which
    # declares a *new* package invalidates the package layer and everything
    # after it. Adding one that declares no new package rebuilds exactly one
    # layer, which is the case the ticket's cache-reuse bullet is about.
    packages = tuple(
        sorted(
            set(declared_packages).union(
                *(set(mcp.system_packages) for mcp in resolved)
            )
            if resolved
            else set(declared_packages)
        )
    )

    return BuildSpec(
        base_reference=base_reference,
        base_digest=base_digest,
        # Sorted by name: a selection is a set, and keying the cache on the
        # order somebody clicked would build the same image twice.
        mcps=tuple(sorted(resolved, key=lambda mcp: mcp.name)),
        system_packages=packages,
    )
