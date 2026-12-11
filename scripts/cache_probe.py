#!/usr/bin/env python3
"""Measure prompt-cache behavior and print marker-table rows. No schedule."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ge_cli_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_cli_core.models.provider_upstreams import (
    PROVIDER_UPSTREAMS,
    SYSTEM_ONLY_POINTS,
    provider_upstream,
)
from ge_core.models.credential import CredentialProvider
from ge_core.models.saved_key_routes import SAVED_KEY_NAME_PATTERN

#: Unmarked call 2 at or above this share caches on its own.
IMPLICIT_SHARE = 0.40
#: Below this share, a mode did not read the cache.
EXPLICIT_FLOOR = 0.05
#: Marked share required before a model is explicit-only.
EXPLICIT_MARKED_MIN = 0.40
#: Marked prompt_tokens more than 5% above unmarked are inflated.
USAGE_INFLATION = 1.05
#: Usage keys a results row keeps. Anything else can echo a credential.
_USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "cost", "cached_tokens")
_DETAIL_FIELDS = ("cached_tokens", "cache_write_tokens")
#: Marked prompt_tokens at 1.5x unmarked are double-counted.
DOUBLE_COUNT = 1.5
#: One repeat is never enough to call marking-hurts.
MIN_HURTS_REPEATS = 2
#: Lines in the nonce prefix; 190 lines land between 5,000 and 6,000 tokens.
PREFIX_LINES = 190
#: Upper bound for one probe call, used before the response arrives. In dollars it
#: covers the recorded 11,867-token Gemini call: $0.00624 estimated, $0.005 charged
#: (gemini_placements.jsonl).
CALL_INPUT_BOUND = 8000
CALL_OUTPUT_BOUND = 64

_Transport = Callable[
    [str, str, dict[str, Any] | None, dict[str, str]], tuple[int, dict[str, Any]]
]

#: Upstreams whose catalog shape this probe reads; the key env is the registry's.
_KEYS = {
    name: PLATFORM_GATEWAY_PROVIDERS[name].api_key_env
    for name in ("openrouter", "cheaperinference")
}
#: Every provider with an upstream row can be probed; one with no platform key in
#: .env is reached through a saved key, `/k/<name>`, with the SE key in `GE_SE_KEY`.
_UPSTREAMS = tuple(provider.value for provider in PROVIDER_UPSTREAMS)
SE_KEY_ENV = "GE_SE_KEY"
_ADJ = (
    "amber",
    "brisk",
    "calm",
    "dense",
    "eager",
    "faint",
    "gentle",
    "hollow",
    "ivory",
    "jagged",
    "keen",
    "lucid",
    "muted",
    "noble",
    "opaque",
    "plain",
)
_NOUN = (
    "relay",
    "harbor",
    "lantern",
    "ledger",
    "meadow",
    "needle",
    "orchard",
    "pillar",
    "quarry",
    "ribbon",
    "signal",
    "timber",
    "valley",
    "window",
    "anchor",
    "beacon",
)
_VERB = (
    "follows",
    "guards",
    "mirrors",
    "tracks",
    "bridges",
    "shelters",
    "measures",
    "outlasts",
)


@dataclass(frozen=True, slots=True)
class Classification:
    """One model's class, and the placement that kept usage exact."""

    model: str
    cls: str
    exact_placement: str | None = None
    note: str = ""
    double_counted: bool = False
    write_priced: bool = False


@dataclass(frozen=True, slots=True)
class OverrideRow:
    """One pasteable exception for the marker table, with its evidence."""

    upstream: str
    field: str
    glob: str
    evidence: str
    probed_on: str
    points: tuple[Mapping[str, object], ...] = ()


@dataclass(frozen=True, slots=True)
class ProbeRun:
    """Spend and records from one probe invocation."""

    spent: float
    stopped: bool
    records: tuple[dict[str, Any], ...]


@dataclass(frozen=True, slots=True)
class _Obs:
    """One call-2 observation used to pair repeats."""

    share: float
    prompt: int
    provider: str | None
    pin: str | None
    rep: int | None
    nonce: str


def env_value(name: str, env_path: Path | None = None) -> str:
    """Read one named value from .env without exporting or printing it."""
    path = env_path or _env_file()
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(name)}\s*=\s*(.*?)\s*$")
    for line in path.read_text(encoding="utf-8").splitlines():
        match = pattern.match(line)
        if match:
            return match.group(1).strip().strip("'\"")
    raise SystemExit(f"{name} missing from .env")


def refuse_output_dir(path: Path) -> Path:
    """Reject an output directory on the OS temp path."""
    resolved = path.expanduser().resolve()
    banned = tuple(
        root.resolve()
        for root in (
            Path(tempfile.gettempdir()),
            Path("/tmp"),
            Path("/private/tmp"),
            Path("/var/tmp"),
        )
    )
    if any(resolved == root or resolved.is_relative_to(root) for root in banned):
        raise SystemExit("--out must not use a tmp directory")
    return resolved


def classify(records: Sequence[Mapping[str, Any]]) -> Classification:
    """Classify one model's records into exactly one cache class."""
    found = classifications(records)
    if len(found) != 1:
        raise ValueError("classify() takes one model's records")
    return found[0]


def classifications(records: Sequence[Mapping[str, Any]]) -> list[Classification]:
    """Classify every model in records; gateway copies are not a second class."""
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        if record.get("via") == "litellm":
            continue
        grouped[str(record.get("model") or "")].append(dict(record))
    return [_classify_one(model, rows) for model, rows in sorted(grouped.items())]


def report(
    records: Sequence[Mapping[str, Any]],
    *,
    pinned: bool = True,
    pin_required: bool = False,
    probed_on: str | None = None,
) -> str:
    """Render the class table, double-count flags, and pasteable override rows."""
    stamped = probed_on or datetime.now(UTC).date().isoformat()
    lines = ["model | class | unmarked | marked | provider | note"]
    flagged: list[str] = []
    rows: list[OverrideRow] = []
    for item in classifications(records):
        model_records = [
            record for record in records if record.get("model") == item.model
        ]
        model_claim = _model_pinned(records, item.model) if pin_required else pinned
        if (
            not model_claim
            and not pin_required
            and _record_upstream(model_records) == "cheaperinference"
            and _one_named_provider(records, item.model)
        ):
            model_claim = True
        label = item.cls
        if not model_claim and item.cls in {
            "explicit-only",
            "marking-hurts",
            "usage-inflated",
        }:
            label = f"{item.cls} (not a claim without --pin-provider)"
        unmarked = _share_text(records, item.model, "unmarked")
        marked = _share_text(records, item.model, "marked")
        providers = _providers(records, item.model)
        row = (item.model, label, unmarked, marked, providers, item.note)
        lines.append(" | ".join(row))
        if item.double_counted:
            flagged.append(item.model)
        rows.extend(_rows_for(item, records, stamped, pinned=model_claim))
    rows.extend(_catalog_gap_rows(records, stamped, {row.glob for row in rows}))
    lines.append("")
    if flagged:
        lines.append("double-counted prompt_tokens: " + ", ".join(flagged))
        lines.append("")
    via = _via_gaps(records)
    if via:
        lines.append("gateway usage:")
        lines.extend(via)
        lines.append("")
    lines.append("override rows:")
    lines.append(render_overrides(rows) or "# none")
    return "\n".join(lines)


def render_overrides(rows: Sequence[OverrideRow]) -> str:
    """Pasteable marker-table lines, each with evidence and probed_on."""
    return "\n".join(_render_row(row) for row in rows)


def catalog_override_rows(
    model_ids: Sequence[str], *, probed_on: str
) -> list[OverrideRow]:
    """Glob rows for write-priced models the live predicate does not mark."""
    evidence = (
        "catalog lists a cache-write price and cache_control_points returned no row"
    )
    return [
        OverrideRow(
            "openrouter",
            "cache_marker_models",
            model_id,
            evidence,
            probed_on,
        )
        for model_id in model_ids
    ]


def openrouter_marker_gaps(catalog_rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """Write-priced OpenRouter ids the live predicate does not mark."""
    gaps: list[str] = []
    for row in catalog_rows:
        price = _catalog_write_price(row)
        model_id = str(row.get("id") or "")
        if price is None or not model_id:
            continue
        if (
            marker_points(
                model_id,
                price,
                upstream="openrouter",
                vendor=_row_vendor(row),
            )
            is None
        ):
            gaps.append(model_id)
    return gaps


def _row_vendor(row: Mapping[str, Any]) -> str | None:
    """The catalog provider name, which CheaperInference uses as the vendor."""
    vendor = row.get("provider")
    return vendor if isinstance(vendor, str) and vendor.strip() else None


def marker_points(
    model_id: str,
    write_price: Decimal | None,
    *,
    upstream: str,
    vendor: str | None = None,
) -> list[dict[str, object]] | None:
    """The live marker predicate for one model, including its catalog vendor."""
    provider = PROVIDER_UPSTREAMS[CredentialProvider(upstream)]
    return provider.cache_control_points(
        model_id, cache_write_price=write_price, vendor=vendor
    )


def make_prefix(nonce: str, lines: int = PREFIX_LINES) -> str:
    """A nonce-unique prefix of about 5,000 to 6,000 tokens."""
    instruction = "Read the reference list below and answer only the final question."
    opening = f"Probe nonce {nonce}. {instruction}"
    body = []
    for index in range(lines):
        first, second = _ADJ[index % 16], _ADJ[(index * 5 + 3) % 16]
        noun, other = _NOUN[(index * 3) % 16], _NOUN[(index * 7 + 1) % 16]
        verb = _VERB[index % 8]
        body.append(
            f"Entry {index}: the {first} {noun} {verb} the {second} {other} "
            f"while gauge {(index * 37) % 991} reads {(index * index + 11) % 983} "
            f"units in zone {(index * 13) % 97}."
        )
    return "\n".join([opening, *body])


def pause(seconds: float) -> None:
    """Wait out the gap between the two calls of one pair."""
    if seconds > 0:
        time.sleep(seconds)


def run_probe(
    *,
    upstream: str,
    models: Sequence[str],
    key: str,
    budget: float,
    gap_seconds: float,
    out: Path,
    repeat: int = 2,
    pin_provider: bool = False,
    via_litellm: str | None = None,
    gateway_key: str | None = None,
    writes: Mapping[str, str | None] | None = None,
    rates: Mapping[str, tuple[float, ...]] | None = None,
    vendors: Mapping[str, str] | None = None,
    transport: _Transport | None = None,
    base: str | None = None,
) -> ProbeRun:
    """Probe models into an empty directory and stop before the next call's bound.
    *base* replaces the upstream's own origin, as a saved-key address does."""
    if repeat < MIN_HURTS_REPEATS:
        raise ValueError("repeat minimum is 2")
    if not math.isfinite(budget) or budget <= 0:
        raise ValueError("budget must be a finite amount above zero")
    if not math.isfinite(gap_seconds) or gap_seconds < 0:
        raise ValueError("gap must be a finite amount of zero or more")
    models = list(dict.fromkeys(models))  # a repeated id would pay for its pairs twice
    directory = refuse_output_dir(out)
    directory.mkdir(parents=True, exist_ok=True)
    if (directory / "results.jsonl").exists() or (directory / "index.json").exists():
        raise ValueError("probe output directory already holds a run")
    if via_litellm and not gateway_key:
        raise ValueError("via-litellm needs its own gateway key")
    send = transport or default_transport
    routed = base is not None
    base = base or _base(upstream)
    spent = 0.0
    last_cost = 0.0
    stopped = False
    written: list[dict[str, Any]] = []

    current_model = ""

    def allow() -> bool:
        """False once the next call's price bound would meet the budget."""
        if spent >= budget:
            return False
        estimate = _next_call_estimate((rates or {}).get(current_model))
        if estimate is not None:
            return spent + estimate < budget
        return not (last_cost and spent + last_cost >= budget)

    def capture(record: dict[str, Any], cost: float | None) -> bool:
        """Append one record and stop when another call would meet the budget."""
        nonlocal spent, last_cost, stopped
        catalog = record.get("catalog")
        vendor = (vendors or {}).get(str(record.get("model") or ""))
        if isinstance(catalog, dict) and vendor:
            catalog["vendor"] = _redact(vendor, key)
        written.append(record)
        _append_jsonl(directory / "results.jsonl", record)
        if cost is None:
            stopped = True
            return False
        spent += cost
        if cost:
            last_cost = cost
        if not allow():
            stopped = True
        return not stopped

    for model in models:
        current_model = model
        if stopped or not allow():
            stopped = True
            break
        tag = _pin_tag(send, base, model, key, pin_provider, upstream)
        if pin_provider and upstream == "openrouter" and tag is None:
            capture(_unpinable(model, upstream), 0.0)
            continue
        for rep in range(repeat):
            if stopped or not allow():
                stopped = True
                break
            unmarked_prompt: int | None = None
            inflated = False
            # A custom marker row is checked only when system-and-last inflates usage;
            # the one such row, google/*, was measured in gemini_placements.jsonl.
            for placement in ("unmarked", "system-and-last"):
                if stopped or not allow():
                    stopped = True
                    break
                call2 = _run_pair(
                    send,
                    base,
                    upstream,
                    model,
                    placement,
                    rep,
                    tag,
                    key,
                    gap_seconds,
                    via_litellm,
                    gateway_key,
                    (writes or {}).get(model),
                    allow,
                    capture,
                    (rates or {}).get(model),
                )
                if placement == "unmarked":
                    unmarked_prompt = call2
                elif (
                    unmarked_prompt
                    and call2
                    and call2 > unmarked_prompt * USAGE_INFLATION
                ):
                    inflated = True
            if inflated and not stopped:
                _run_pair(
                    send,
                    base,
                    upstream,
                    model,
                    "system",
                    rep,
                    tag,
                    key,
                    gap_seconds,
                    via_litellm,
                    gateway_key,
                    (writes or {}).get(model),
                    allow,
                    capture,
                    (rates or {}).get(model),
                )
    _write_json(
        directory / "index.json",
        {
            "ran": ["probe"],
            "models": {upstream: list(models)},
            **({"base": base} if routed else {}),
            "spent_usd": round(spent, 4),
            "stopped_at_cap": stopped,
        },
    )
    return ProbeRun(spent, stopped, tuple(written))


def catalog_token_rates(
    payload: Mapping[str, Any], upstream: str
) -> dict[str, tuple[float, float, float]]:
    """Input, output, and cache-write rates. A missing token price leaves it out."""
    rows = payload.get("data")
    found: dict[str, tuple[float, float, float]] = {}
    if not isinstance(rows, list):
        return found
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        pricing = row.get("pricing") if isinstance(row.get("pricing"), dict) else {}
        if upstream == "openrouter":
            incoming = _positive(pricing.get("prompt")) or 0.0
            outgoing = _positive(pricing.get("completion")) or 0.0
            write = _positive(pricing.get("input_cache_write")) or 0.0
        else:
            incoming = (_positive(pricing.get("input_per_million")) or 0.0) / 1_000_000
            outgoing = (_positive(pricing.get("output_per_million")) or 0.0) / 1_000_000
            write = (
                _positive(pricing.get("cache_write_input_per_million")) or 0.0
            ) / 1_000_000
        if incoming and outgoing:
            found[str(row["id"])] = (incoming, outgoing, write)
    return found


def catalog_vendors(payload: Mapping[str, Any]) -> dict[str, str]:
    """Catalog vendor names keyed by model id. A blank provider is omitted."""
    rows = payload.get("data")
    found: dict[str, str] = {}
    if not isinstance(rows, list):
        return found
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        vendor = _row_vendor(row)
        if vendor is not None:
            found[str(row["id"])] = vendor
    return found


def catalog_write_prices(
    payload: Mapping[str, Any], upstream: str
) -> dict[str, str | None]:
    """OpenRouter write-price strings.
    A CheaperInference write price is not a signal."""
    rows = payload.get("data")
    found: dict[str, str | None] = {}
    if not isinstance(rows, list) or upstream != "openrouter":
        return found
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        pricing = row.get("pricing") if isinstance(row.get("pricing"), dict) else {}
        found[str(row["id"])] = _decimal_text(pricing.get("input_cache_write"))
    return found


def select_models(
    payload: Mapping[str, Any], selector: str, upstream: str
) -> list[str]:
    """Catalog ids listing a cache price, or each author's cheapest such model."""
    rows = payload.get("data")
    models = rows if isinstance(rows, list) else []
    priced = [
        row
        for row in models
        if isinstance(row, dict) and _lists_cache_price(row, upstream)
    ]
    # Ids and pin tags name models and endpoints sent back to the host that returned
    # them, and that host already holds the key; vendor, provider and error are text.
    if selector == "cache-price":
        return [str(row["id"]) for row in priced if row.get("id")]
    by_author: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for row in priced:
        model_id = str(row.get("id") or "")
        if not model_id:
            continue
        by_author[_author(row, upstream, model_id)].append(
            (_prompt_price(row, upstream), model_id)
        )
    chosen: list[str] = []
    for _author_name, group in sorted(by_author.items()):
        group.sort()
        chosen.append(group[0][1])
    return chosen


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Do not follow a redirect. The bearer would be copied to the next host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        """Refuse the redirect."""
        return None


def default_transport(
    method: str, url: str, body: dict[str, Any] | None, headers: dict[str, str]
) -> tuple[int, dict[str, Any]]:
    """One JSON request. The key stays in the header and is not recorded.
    An env proxy is not used, so a loopback bearer stays on that host."""
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(request, timeout=180) as response:
            parsed = json.loads(response.read().decode())
            # A body that is not a JSON object fails like one that cannot be read.
            if not isinstance(parsed, dict):
                return 0, {"exception": "transport failure"}
            return response.status, parsed
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"raw": raw[:500]}
        return exc.code, parsed if isinstance(parsed, dict) else {"raw": raw[:500]}
    except Exception:
        return 0, {"exception": "transport failure"}


def main(argv: Sequence[str] | None = None) -> int:
    """Run one probe from the command line and print the report."""
    args = _parser().parse_args(list(argv) if argv is not None else None)
    if args.repeat < MIN_HURTS_REPEATS:
        print("--repeat minimum is 2", file=sys.stderr)
        return 2
    if bool(args.models) == bool(args.from_catalog):
        print("pass exactly one of --models or --from-catalog", file=sys.stderr)
        return 2
    out = refuse_output_dir(Path(args.out))
    # An empty name, as an unset shell variable gives, is refused there.
    if args.via_saved_key is not None:
        return _saved_key_main(args, out)
    if args.upstream not in _KEYS:
        print(
            f"{args.upstream} has no platform key in .env: use --via-saved-key",
            file=sys.stderr,
        )
        return 2
    key = env_value(_KEYS[args.upstream])
    writes: dict[str, str | None] | None = None
    rates: dict[str, tuple[float, float, float]] | None = None
    status, payload = default_transport(
        "GET", _base(args.upstream) + "/models", None, _headers(key)
    )
    if status != 200:
        print(f"catalog request failed: {status}", file=sys.stderr)
        return 1
    if args.models:
        models = [item.strip() for item in args.models.split(",") if item.strip()]
    else:
        models = select_models(payload, args.from_catalog, args.upstream)
    writes = catalog_write_prices(payload, args.upstream)
    rates = catalog_token_rates(payload, args.upstream)
    vendors = catalog_vendors(payload)
    if args.via_litellm:
        _gateway_base(args.via_litellm)
    gateway_key = env_value("LITELLM_MASTER_KEY") if args.via_litellm else None
    result = run_probe(
        upstream=args.upstream,
        models=models,
        key=key,
        budget=args.budget,
        gap_seconds=args.gap_seconds,
        out=out,
        repeat=args.repeat,
        pin_provider=args.pin_provider,
        via_litellm=args.via_litellm,
        gateway_key=gateway_key,
        writes=writes,
        rates=rates,
        vendors=vendors,
    )
    pin_required = bool(args.pin_provider) and args.upstream == "openrouter"
    print(
        report(
            result.records,
            pinned=False,
            pin_required=pin_required,
        )
    )
    print(f"spent=${result.spent:.4f} stopped_before_cap={result.stopped}")
    return 0


def saved_key_base(gateway: str, name: str) -> str:
    """The OpenAI-shaped origin of the saved key *name* behind *gateway*."""
    if re.fullmatch(SAVED_KEY_NAME_PATTERN, name) is None:
        raise ValueError("a saved key name holds only a-z, 0-9 and _")
    return f"{_gateway_base(gateway)}/k/{name}/v1"


def _price_ceiling(text: str | None) -> tuple[float, float] | None:
    """`IN,OUT` dollars per million tokens as per-token rates; None unless both are
    amounts above zero."""
    parts = (text or "").split(",")
    if len(parts) != 2:
        return None
    rates = [_positive(part.strip()) for part in parts]
    if rates[0] is None or rates[1] is None:
        return None
    return rates[0] / 1_000_000, rates[1] / 1_000_000


def _saved_key_main(args: argparse.Namespace, out: Path) -> int:
    """Probe one saved key through the gateway as an SE key's caller would: no
    upstream key, no catalog, and a budget priced at the caller's ceiling."""
    rate = _price_ceiling(args.price_ceiling)
    if not args.models or args.via_litellm or args.pin_provider or rate is None:
        print(
            "--via-saved-key takes --models and --price-ceiling IN,OUT, and neither"
            " --via-litellm nor --pin-provider",
            file=sys.stderr,
        )
        return 2
    key = os.environ.get(SE_KEY_ENV, "")
    if not key:
        print(f"{SE_KEY_ENV} is not set", file=sys.stderr)
        return 2
    gateway = args.gateway or env_value("GE_METER__LITELLM_PUBLIC_BASE_URL")
    try:
        base = saved_key_base(gateway, args.via_saved_key)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    models = [item.strip() for item in args.models.split(",") if item.strip()]
    # An SE key cannot ask the gateway which provider a saved key is for, so
    # --upstream is the operator's label here, as it is in a direct probe.
    result = run_probe(
        upstream=args.upstream,
        models=models,
        key=key,
        budget=args.budget,
        gap_seconds=args.gap_seconds,
        out=out,
        repeat=args.repeat,
        rates=dict.fromkeys(models, rate),
        base=base,
    )
    print(saved_key_report(result.records))
    print(f"spent=${result.spent:.4f} stopped_before_cap={result.stopped}")
    return 0


def saved_key_report(records: Sequence[Mapping[str, Any]]) -> str:
    """Call-2 cache-read shares per model through a saved key. The gateway may mark an
    unmarked call, so this names no provider class and prints no override rows."""
    lines = ["model | unmarked by the client | marked by the client | failed calls"]
    for model in dict.fromkeys(str(record.get("model")) for record in records):
        unmarked = _share_text(records, model, "unmarked")
        marked = _share_text(records, model, "marked")
        refused = Counter(
            int(record.get("status") or 0)
            for record in records
            if record.get("model") == model and record.get("status") != 200
        )
        failed = ", ".join(f"{status} x{n}" for status, n in sorted(refused.items()))
        lines.append(f"{model} | {unmarked} | {marked} | {failed or 'none'}")
    lines.append("")
    lines.append(
        "Cache reads through the gateway, which may add markers to an unmarked call;"
        " not a provider class."
    )
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    """The probe command line. --out is required and has no default."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", required=True, choices=_UPSTREAMS)
    parser.add_argument("--models", default=None)
    parser.add_argument(
        "--from-catalog", choices=("cache-price", "cheapest"), default=None
    )
    parser.add_argument("--pin-provider", action="store_true")
    parser.add_argument("--budget", type=float, default=5.0)
    parser.add_argument("--gap-seconds", type=float, default=12.0)
    parser.add_argument("--out", required=True)
    parser.add_argument("--via-litellm", default=None)
    parser.add_argument("--via-saved-key", default=None)
    parser.add_argument("--gateway", default=None)
    parser.add_argument("--price-ceiling", default=None)
    parser.add_argument("--repeat", type=int, default=2)
    return parser


def _classify_one(model: str, records: list[dict[str, Any]]) -> Classification:
    """Apply the class rules, in the order a single run must not skip."""
    write_priced = _write_priced(records)
    double = _double_counted(records)
    if any(int(record.get("status") or 0) != 200 for record in records):
        return Classification(
            model,
            "error",
            note="non-200",
            double_counted=double,
            write_priced=write_priced,
        )
    exact = _exact_placement(records)
    if _usage_inflated(records):
        inflated = _pairs(
            _observations(records, "unmarked"),
            _observations(records, "system-and-last"),
        )
        if inflated and any(
            not _same_provider(left, right) for left, right in inflated
        ):
            return Classification(
                model, "provider-confound", None, "", double, write_priced
            )
        note = exact or "no placement kept prompt_tokens within 5% of unmarked"
        return Classification(
            model, "usage-inflated", exact, note, double, write_priced
        )
    unmarked = _observations(records, "unmarked")
    marked = _observations(records, "system") or _observations(
        records, "system-and-last"
    )
    pairs = _pairs(unmarked, marked)
    hurts = [
        (left.share >= IMPLICIT_SHARE and right.share < left.share / 2)
        for left, right in pairs
    ]
    note = ""
    mismatched = any(not _same_provider(left, right) for left, right in pairs)
    if _flips([item.share for item in unmarked]) or _flips(
        [item.share for item in marked]
    ):
        cls = "flaky"
    elif len(hurts) >= MIN_HURTS_REPEATS and all(hurts) and mismatched:
        cls = "provider-confound"
    elif len(hurts) >= MIN_HURTS_REPEATS and all(hurts):
        cls = "marking-hurts"
    elif any(hurts) and not all(hurts):
        cls = "flaky"
    elif unmarked and all(item.share >= IMPLICIT_SHARE for item in unmarked):
        cls = "implicit"
    elif mismatched:
        cls = "provider-confound"
    elif (
        len(pairs) >= MIN_HURTS_REPEATS
        and unmarked
        and marked
        and all(item.share < EXPLICIT_FLOOR for item in unmarked)
        and all(item.share >= EXPLICIT_MARKED_MIN for item in marked)
        and all(_same_provider(left, right) for left, right in pairs)
    ):
        cls = "explicit-only"
    elif (
        unmarked
        and marked
        and all(item.share < EXPLICIT_FLOOR for item in unmarked)
        and all(item.share < EXPLICIT_FLOOR for item in marked)
    ):
        cls = "neither"
        note = "retest with a longer gap"
    else:
        # No usable pair lands here. flaky and error both print no row, and a run
        # cut short says so on the stopped_before_cap line.
        cls = "flaky"
    return Classification(model, cls, None, note, double, write_priced)


def _inflation_exact_repeats(records: Sequence[Mapping[str, Any]]) -> set[int]:
    """Repeats that inflated system-and-last and cached on a close system placement."""
    unmarked = _observations(records, "unmarked")
    inflated = {
        left.rep
        for left, right in _pairs(unmarked, _observations(records, "system-and-last"))
        if left.rep is not None
        and _same_provider(left, right)
        and right.prompt > left.prompt * USAGE_INFLATION
    }
    exact = {
        left.rep
        for left, right in _pairs(unmarked, _observations(records, "system"))
        if left.rep is not None
        and _same_provider(left, right)
        and _matched_prompt(left, right)
        and right.share >= EXPLICIT_MARKED_MIN
    }
    return {rep for rep in inflated & exact if rep is not None}


def _observations(records: Sequence[Mapping[str, Any]], placement: str) -> list[_Obs]:
    """Direct call-2 shares for one placement."""
    found: list[_Obs] = []
    for record in records:
        if record.get("via") == "litellm":
            continue
        if record.get("call") != 2 or _placement(record) != placement:
            continue
        share = _share(record)
        prompt = _prompt(record)
        if share is None or prompt is None:
            continue
        catalog = (
            record.get("catalog") if isinstance(record.get("catalog"), dict) else {}
        )
        rep = catalog.get("rep") if isinstance(catalog, dict) else None
        pin = catalog.get("pin") if isinstance(catalog, dict) else None
        found.append(
            _Obs(
                share,
                prompt,
                _text(record.get("provider")),
                _text(pin),
                rep if isinstance(rep, int) else None,
                str(record.get("nonce") or ""),
            )
        )
    return found


def _pairs(unmarked: Sequence[_Obs], marked: Sequence[_Obs]) -> list[tuple[_Obs, _Obs]]:
    """Pair modes that share a pin and repeat, else zip the unpinned nonces."""
    pairs: list[tuple[_Obs, _Obs]] = []
    used_unmarked: set[int] = set()
    used_marked: set[int] = set()
    by_unmarked: dict[tuple[str | None, int], int] = {}
    by_marked: dict[tuple[str | None, int], int] = {}
    for index, item in enumerate(unmarked):
        if item.rep is not None:
            by_unmarked[(item.pin, item.rep)] = index
    for index, item in enumerate(marked):
        if item.rep is not None:
            by_marked[(item.pin, item.rep)] = index
    for key, index in by_unmarked.items():
        other = by_marked.get(key)
        if other is None:
            continue
        pairs.append((unmarked[index], marked[other]))
        used_unmarked.add(index)
        used_marked.add(other)
    left = [item for index, item in enumerate(unmarked) if index not in used_unmarked]
    right = [item for index, item in enumerate(marked) if index not in used_marked]
    pins = sorted({item.pin for item in [*left, *right]}, key=lambda value: value or "")
    for pin in pins:
        pending_left = sorted(
            (item for item in left if item.pin == pin), key=lambda item: item.nonce
        )
        pending_right = sorted(
            (item for item in right if item.pin == pin), key=lambda item: item.nonce
        )
        for index in range(min(len(pending_left), len(pending_right))):
            pairs.append((pending_left[index], pending_right[index]))
    return pairs


def _flips(shares: Sequence[float]) -> bool:
    """Whether one mode is both a hit and a miss across repeats."""
    return any(share >= IMPLICIT_SHARE for share in shares) and any(
        share < EXPLICIT_FLOOR for share in shares
    )


def _usage_inflated(records: Sequence[Mapping[str, Any]]) -> bool:
    """One matched repeat's system-and-last prompt grew past unmarked."""
    return any(
        _same_provider(left, right) and right.prompt > left.prompt * USAGE_INFLATION
        for left, right in _pairs(
            _observations(records, "unmarked"),
            _observations(records, "system-and-last"),
        )
    )


def _matched_prompt(left: _Obs, right: _Obs) -> bool:
    """The marked prompt stayed within 5% of this repeat's unmarked prompt."""
    return abs(right.prompt - left.prompt) <= left.prompt * (USAGE_INFLATION - 1)


def _exact_placement(records: Sequence[Mapping[str, Any]]) -> str | None:
    """The placement that stayed close on each repeat and read the cache."""
    unmarked = _observations(records, "unmarked")
    for placement, name in (
        ("system", "system-only"),
        ("system-and-last", "system-and-last"),
    ):
        pairs = [
            (left, right)
            for left, right in _pairs(unmarked, _observations(records, placement))
            if _same_provider(left, right)
        ]
        if pairs and all(
            _matched_prompt(left, right) and right.share >= EXPLICIT_MARKED_MIN
            for left, right in pairs
        ):
            return name
    return None


def _double_counted(records: Sequence[Mapping[str, Any]]) -> bool:
    """Whether any marked prompt_tokens count is at least 1.5x unmarked."""
    # Not paired by repeat: recorded drift for one prompt is at most 1.017x, and a
    # model near 1.5x is already usage-inflated, so pairing would not change a class.
    unmarked = _prompts(records, "unmarked")
    marked = [*_prompts(records, "system"), *_prompts(records, "system-and-last")]
    if not unmarked or not marked:
        return False
    return max(marked) >= min(unmarked) * DOUBLE_COUNT


def _rows_for(
    item: Classification,
    records: Sequence[Mapping[str, Any]],
    probed_on: str,
    *,
    pinned: bool,
) -> list[OverrideRow]:
    """Probe-class rows. An unpinned run does not claim a marker effect."""
    if not pinned:
        return []
    model_records = [
        dict(record) for record in records if record.get("model") == item.model
    ]
    upstream = _record_upstream(model_records)
    price = _record_write_price(model_records)
    points = marker_points(
        item.model, price, upstream=upstream, vendor=_record_vendor(model_records)
    )
    marked = points is not None
    evidence = (
        f"class {item.cls}; write_priced={str(item.write_priced).lower()}; "
        f"exact_placement={item.exact_placement or 'none'}"
    )
    rows: list[OverrideRow] = []
    repeated = len(_inflation_exact_repeats(model_records)) >= MIN_HURTS_REPEATS
    needs_marker_row = item.cls == "explicit-only" or (
        item.cls == "usage-inflated"
        and item.exact_placement == "system-only"
        and repeated
    )
    if needs_marker_row and not marked:
        rows.append(
            OverrideRow(
                upstream, "cache_marker_models", item.model, evidence, probed_on
            )
        )
    # ProviderUpstream.cache_marker_points is the reader: cache_control_points()
    # returns the first matching row and provider_sync hands it to LiteLLM, so a
    # row pasted from here takes effect with no second reader in this script.
    system_only = [dict(point) for point in SYSTEM_ONLY_POINTS]
    if (
        item.cls == "usage-inflated"
        and item.exact_placement == "system-only"
        and points != system_only
        and repeated
    ):
        rows.append(
            OverrideRow(
                upstream,
                "cache_marker_points",
                item.model,
                evidence,
                probed_on,
                SYSTEM_ONLY_POINTS,
            )
        )
    return rows


def _catalog_gap_rows(
    records: Sequence[Mapping[str, Any]], probed_on: str, already: set[str]
) -> list[OverrideRow]:
    """One glob row per write-priced model the live predicate does not mark."""
    rows: list[OverrideRow] = []
    seen: set[str] = set()
    adverse = {
        item.model
        for item in classifications(records)
        if item.cls
        in {
            "marking-hurts",
            "flaky",
            "error",
            "implicit",
            "usage-inflated",
            "provider-confound",
        }
    }
    evidence = (
        "catalog lists a cache-write price and cache_control_points returned no row"
    )
    for record in records:
        if record.get("via") == "litellm":
            continue
        model = str(record.get("model") or "")
        if not model or model in already or model in seen or model in adverse:
            continue
        price = _record_write_price([record])
        if price is None:
            continue
        upstream = _record_upstream([record])
        seen.add(model)
        if (
            marker_points(
                model, price, upstream=upstream, vendor=_record_vendor([record])
            )
            is not None
        ):
            continue
        rows.append(
            OverrideRow(upstream, "cache_marker_models", model, evidence, probed_on)
        )
    return rows


def _render_row(row: OverrideRow) -> str:
    """One comment plus the tuple item a human pastes into the marker table."""
    comment = f"# evidence: {row.evidence}; probed_on: {row.probed_on}"
    if row.field == "cache_marker_points":
        body = ", ".join(json.dumps(dict(point)) for point in row.points)
        return f"{comment}\n({json.dumps(row.glob)}, ({body},)),"
    if row.field == "exclude":
        return f"{comment}\n# exclude from markers: {json.dumps(row.glob)}"
    return f"{comment}\n{json.dumps(row.glob)},"


def _placement_pair(
    send: _Transport,
    url: str,
    upstream: str,
    model: str,
    placement: str,
    rep: int,
    tag: str | None,
    key: str,
    gap_seconds: float,
    nonce: str,
    write_price: str | None,
    via: str | None,
    allow: Callable[[], bool],
    capture: Callable[[dict[str, Any], float | None], bool],
    rate: tuple[float, float] | None = None,
) -> tuple[int | None, bool]:
    """Call 1, the gap, then call 2. Returns call 2's prompt and whether it ran."""
    call2: int | None = None
    for call in (1, 2):
        if not allow():
            return call2, False
        record, cost = _post_chat(
            send,
            url,
            key,
            upstream,
            model,
            placement,
            call,
            rep,
            nonce,
            tag,
            write_price,
            via,
            rate,
        )
        if call == 2 and isinstance(record.get("prompt"), int):
            call2 = record["prompt"]
        if not capture(record, cost):
            return call2, False
        if call == 1:
            # A non-200 with no usage stops the run (cost unknown). One that reports
            # a cost was never recorded in the sampled calls, so only this pair ends.
            if record.get("status") != 200:
                return call2, False
            pause(gap_seconds)
    return call2, True


def _same_provider(left: _Obs, right: _Obs) -> bool:
    """Both observations name the same serving provider."""
    return bool(left.provider) and left.provider == right.provider


def _one_named_provider(records: Sequence[Mapping[str, Any]], model: str) -> bool:
    """Call 2 of this model names one serving provider."""
    names = {
        _text(record.get("provider"))
        for record in records
        if record.get("model") == model
        and record.get("call") == 2
        and record.get("via") != "litellm"
    }
    return len(names) == 1 and None not in names


def _loopback(host: str) -> bool:
    """Localhost and loopback addresses stay on this machine."""
    if host.casefold() == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _gateway_base(url: str) -> str:
    """HTTPS, or HTTP on loopback, before the master key is sent."""
    parsed = urlsplit(url)
    host = parsed.hostname
    if parsed.scheme == "https" and host:
        return url.rstrip("/")
    if parsed.scheme == "http" and host and _loopback(host):
        return url.rstrip("/")
    raise ValueError("gateway URL must use HTTPS outside loopback")


def _run_pair(
    send: _Transport,
    base: str,
    upstream: str,
    model: str,
    placement: str,
    rep: int,
    tag: str | None,
    key: str,
    gap_seconds: float,
    via_litellm: str | None,
    gateway_key: str | None,
    write_price: str | None,
    allow: Callable[[], bool],
    capture: Callable[[dict[str, Any], float | None], bool],
    rate: tuple[float, float] | None = None,
) -> int | None:
    """The direct pair, then the gateway pair on its own gap."""
    if via_litellm:
        via_litellm = _gateway_base(via_litellm)
    nonce = uuid.uuid4().hex[:12]
    call2, finished = _placement_pair(
        send,
        base.rstrip("/") + "/chat/completions",
        upstream,
        model,
        placement,
        rep,
        tag,
        key,
        gap_seconds,
        nonce,
        write_price,
        None,
        allow,
        capture,
        rate,
    )
    if via_litellm and finished:
        _placement_pair(
            send,
            via_litellm.rstrip("/") + "/chat/completions",
            upstream,
            model,
            placement,
            rep,
            tag,
            gateway_key or "",
            gap_seconds,
            nonce,
            write_price,
            "litellm",
            allow,
            capture,
            rate,
        )
    return call2


def _post_chat(
    send: _Transport,
    url: str,
    key: str,
    upstream: str,
    model: str,
    placement: str,
    call: int,
    rep: int,
    nonce: str,
    tag: str | None,
    write_price: str | None,
    via: str | None,
    rate: tuple[float, float] | None = None,
) -> tuple[dict[str, Any], float | None]:
    """Post one chat body with the key for that URL and shape its record."""
    body = _chat_body(model, nonce, placement, tag, upstream, call)
    if via:
        try:
            body["model"] = PLATFORM_GATEWAY_PROVIDERS[upstream].model_name(model)
        except ValueError:
            return _gateway_unroutable(model, placement, call, rep, nonce), 0.0
    session = nonce if upstream == "cheaperinference" else None
    status, payload = send("POST", url, body, _headers(key, session=session))
    record = _shape_record(
        status,
        payload,
        upstream,
        model,
        placement,
        call,
        rep,
        nonce,
        tag,
        key,
        write_price,
    )
    if via:
        record["via"] = via
    return record, _call_cost(record, rate)


def _shape_record(
    status: int,
    payload: Mapping[str, Any],
    upstream: str,
    model: str,
    placement: str,
    call: int,
    rep: int,
    nonce: str,
    tag: str | None,
    key: str,
    write_price: str | None,
) -> dict[str, Any]:
    """One results.jsonl object in the 2026-11-07 shape, plus placement."""
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    details = (
        usage.get("prompt_tokens_details")
        if isinstance(usage.get("prompt_tokens_details"), dict)
        else {}
    )
    extra = {"provider": {"order": [tag], "allow_fallbacks": False}} if tag else None
    error = None if status == 200 else _redact(json.dumps(payload), key)[:400]
    cached = _finite_count(details.get("cached_tokens"))
    if cached is None:
        cached = _finite_count(usage.get("cached_tokens"))
    return {
        "status": status,
        "secs": 0,
        "prompt": _finite_count(usage.get("prompt_tokens")),
        "completion": _finite_count(usage.get("completion_tokens")),
        "cached": cached,
        "write": _finite_count(details.get("cache_write_tokens")),
        "cost": _finite_count(usage.get("cost")),
        "provider": _redact(payload["provider"], key)
        if isinstance(payload.get("provider"), str)
        else None,
        "usage_raw": _kept_usage(usage),
        "error": error,
        "model": model,
        "mode": "unmarked" if placement == "unmarked" else "marked",
        "placement": placement,
        "call": call,
        "nonce": nonce,
        "upstream": upstream,
        "catalog": {"rep": rep, "pin": tag, "write": write_price},
        "extra": extra,
    }


def _chat_body(
    model: str, nonce: str, placement: str, tag: str | None, upstream: str, call: int
) -> dict[str, Any]:
    """One chat body. Marked placements carry an ephemeral cache_control block."""
    text = make_prefix(nonce)
    user = f"Reply with the single word OK. Call {call}."
    if placement == "unmarked":
        system: str | list[dict[str, Any]] = text
        user_content: str | list[dict[str, Any]] = user
    elif placement == "system":
        system = [
            {"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}
        ]
        user_content = user
    else:
        system = [
            {"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}
        ]
        user_content = [
            {"type": "text", "text": user, "cache_control": {"type": "ephemeral"}}
        ]
    body: dict[str, Any] = {
        "model": model,
        "temperature": 0,
        "max_tokens": 32,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ],
    }
    if upstream == "openrouter":
        body["usage"] = {"include": True}
    if tag:
        body["provider"] = {"order": [tag], "allow_fallbacks": False}
    return body


def _pin_tag(
    send: _Transport,
    base: str,
    model: str,
    key: str,
    pin_provider: bool,
    upstream: str,
) -> str | None:
    """The first live OpenRouter endpoint tag when a marker claim must be pinned."""
    if not pin_provider or upstream != "openrouter":
        return None
    status, payload = send(
        "GET", f"{base}/models/{model}/endpoints", None, _headers(key)
    )
    if status != 200:
        return None
    data = payload.get("data")
    endpoints = data.get("endpoints") if isinstance(data, dict) else data
    if not isinstance(endpoints, list):
        return None
    live = [
        item.get("tag")
        for item in endpoints
        if isinstance(item, dict) and item.get("tag") and item.get("uptime_last_30m")
    ]
    if not live:
        return None
    # A tag names an endpoint sent back to the host that listed it; see select_models.
    return str(live[0])


def _unpinable(model: str, upstream: str) -> dict[str, Any]:
    """An error record when a marker claim was asked for and no endpoint pin exists."""
    return {
        "status": 0,
        "model": model,
        "mode": "unmarked",
        "placement": "unmarked",
        "call": 2,
        "provider": None,
        "error": "no endpoint to pin",
        "upstream": upstream,
        "catalog": {"rep": 0, "pin": None, "write": None},
        "usage_raw": {},
    }


def _via_gaps(records: Sequence[Mapping[str, Any]]) -> list[str]:
    """Gateway prompt-token mismatches, and comparisons that returned none.
    Cached shares are not compared; the class rules read the direct calls only."""
    direct: dict[tuple[object, ...], object] = {}
    for record in records:
        if record.get("via") == "litellm":
            continue
        key = (
            record.get("model"),
            record.get("nonce"),
            record.get("call"),
            record.get("placement"),
        )
        direct[key] = record.get("prompt")
    gaps: list[str] = []
    for record in records:
        if record.get("via") != "litellm":
            continue
        model = record.get("model")
        status = int(record.get("status") or 0)
        prompt = record.get("prompt")
        if status != 200 or not isinstance(prompt, int):
            gaps.append(f"{model} gateway comparison unavailable (status {status})")
            continue
        base = direct.get(
            (model, record.get("nonce"), record.get("call"), record.get("placement"))
        )
        if not isinstance(base, int) or base <= 0:
            gaps.append(f"{model} gateway comparison unavailable (no direct baseline)")
            continue
        if abs(prompt - base) > base * (USAGE_INFLATION - 1):
            gaps.append(f"{model} via-litellm {prompt} against {base}")
    return gaps


def _headers(key: str, *, session: str | None = None) -> dict[str, str]:
    """Request headers. Callers must not write this mapping into the report."""
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "User-Agent": "ge-cache-probe/1",
    }
    # x-ci-prompt-cache-session is the only x-ci control sent. x-ci-model-lock and
    # x-ci-prompt-cache are not in this repo's contract and have no live probe here.
    if session:
        headers["x-ci-prompt-cache-session"] = session
    return headers


def _env_file() -> Path:
    """The worktree .env, else the main checkout's.
    Values are read and never printed."""
    root = Path(__file__).resolve().parents[1]
    direct = root / ".env"
    if direct.is_file():
        return direct
    common = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    if common.returncode == 0:
        main_env = Path(common.stdout.strip()).resolve().parent / ".env"
        if main_env.is_file():
            return main_env
    raise SystemExit(".env missing")


def _write_json(path: Path, record: Mapping[str, Any]) -> None:
    """Replace the index so a second run stays one JSON object."""
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")


def _append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    """Append one JSON object to the results log."""
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def _model_pinned(records: Sequence[Mapping[str, Any]], model: str) -> bool:
    """Whether this model's calls, ignoring an unpinable stub, sent a pin."""
    own = [
        record
        for record in records
        if record.get("model") == model
        and record.get("via") != "litellm"
        and record.get("error") != "no endpoint to pin"
    ]
    if not own:
        return False
    return all(_record_has_pin(record) for record in own)


def _record_has_pin(record: Mapping[str, Any]) -> bool:
    """Whether one call body asked the provider to stay on one endpoint."""
    extra = record.get("extra")
    provider = extra.get("provider") if isinstance(extra, dict) else None
    order = provider.get("order") if isinstance(provider, dict) else None
    return bool(order)


def _catalog_write_price(row: Mapping[str, Any]) -> Decimal | None:
    """OpenRouter's cache-write price, absent when the catalog leaves it blank."""
    pricing = row.get("pricing")
    raw = pricing.get("input_cache_write") if isinstance(pricing, dict) else None
    text = _decimal_text(raw)
    if text is None:
        return None
    return Decimal(text)


def _decimal_text(raw: object) -> str | None:
    """A finite decimal string, or None when the value is blank or not one."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        number = Decimal(raw)
    except InvalidOperation:
        return None
    if not number.is_finite():
        return None
    return raw


def _kept_usage(usage: Mapping[str, Any]) -> dict[str, Any]:
    """Finite usage counts the probe reads. Other keys and strings are dropped."""
    kept = {
        name: number
        for name in _USAGE_FIELDS
        if (number := _finite_count(usage.get(name))) is not None
    }
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict):
        nested = {
            name: number
            for name in _DETAIL_FIELDS
            if (number := _finite_count(details.get(name))) is not None
        }
        if nested:
            kept["prompt_tokens_details"] = nested
    return kept


def _record_vendor(records: Sequence[Mapping[str, Any]]) -> str | None:
    """The catalog vendor stored on a probe record, if it has one."""
    for record in records:
        catalog = record.get("catalog")
        vendor = catalog.get("vendor") if isinstance(catalog, dict) else None
        if isinstance(vendor, str) and vendor.strip():
            return vendor
    return None


def _record_write_price(records: Sequence[Mapping[str, Any]]) -> Decimal | None:
    """The catalog write price stored on a probe record, if it has one."""
    for record in records:
        catalog = record.get("catalog")
        raw = catalog.get("write") if isinstance(catalog, dict) else None
        text = _decimal_text(raw)
        if text is not None:
            return Decimal(text)
    return None


def _write_priced(records: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the catalog write price on these records is positive."""
    price = _record_write_price(records)
    return price is not None and price > 0


def _record_upstream(records: Sequence[Mapping[str, Any]]) -> str:
    """Which upstream a record came from; a slashless id is CheaperInference."""
    for record in records:
        named = record.get("upstream")
        if named in _UPSTREAMS:
            return str(named)
        part = str(record.get("part") or "")
        if part.startswith("ci"):
            return "cheaperinference"
    model = str(records[0].get("model") or "") if records else ""
    return "openrouter" if "/" in model else "cheaperinference"


def _placement(record: Mapping[str, Any]) -> str:
    """Placement name; 2026-11-07 marked rows are the system block only."""
    named = record.get("placement")
    if isinstance(named, str) and named:
        return named
    if record.get("mode") == "marked":
        return "system"
    return "unmarked"


def _share(record: Mapping[str, Any]) -> float | None:
    """Cached tokens divided by prompt tokens, or None when the prompt is missing."""
    prompt = _prompt(record)
    if prompt is None:
        return None
    return _numeric(record.get("cached")) / prompt


def _prompt(record: Mapping[str, Any]) -> int | None:
    """prompt_tokens from the record, under the 2026-11-07 key or the raw usage."""
    value = record.get("prompt")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    usage = record.get("usage_raw")
    tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
    if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens > 0:
        return tokens
    return None


def _prompts(records: Sequence[Mapping[str, Any]], placement: str) -> list[int]:
    """Direct call-2 prompt_tokens for one placement; gateway copies excluded."""
    found: list[int] = []
    for record in records:
        if record.get("via") == "litellm":
            continue
        if record.get("call") != 2 or _placement(record) != placement:
            continue
        prompt = _prompt(record)
        if prompt is not None:
            found.append(prompt)
    return found


def _share_text(records: Sequence[Mapping[str, Any]], model: str, mode: str) -> str:
    """Call-2 shares for the table, joined when a model was repeated."""
    shares = [
        _share(record)
        for record in records
        if record.get("via") != "litellm"
        and record.get("model") == model
        and record.get("call") == 2
        and record.get("mode") == mode
    ]
    shown = [f"{share:.0%}" for share in shares if share is not None]
    return ",".join(shown) if shown else "-"


def _providers(records: Sequence[Mapping[str, Any]], model: str) -> str:
    """Serving providers seen on call 2, in first-seen order."""
    names: list[str] = []
    for record in records:
        if record.get("via") == "litellm":
            continue
        if record.get("model") != model or record.get("call") != 2:
            continue
        name = record.get("provider")
        if isinstance(name, str) and name not in names:
            names.append(name)
    return ",".join(names) if names else "-"


def _lists_cache_price(row: Mapping[str, Any], upstream: str) -> bool:
    """Whether the catalog row lists a cache read or, on OpenRouter, a write price."""
    pricing = row.get("pricing") if isinstance(row.get("pricing"), dict) else {}
    if upstream == "openrouter":
        keys = ("input_cache_read", "input_cache_write")
    else:
        keys = ("cache_read_input_per_million",)
    return any(_positive(pricing.get(key)) for key in keys)


def _prompt_price(row: Mapping[str, Any], upstream: str) -> float:
    """The input price used to pick an author's cheapest model."""
    pricing = row.get("pricing") if isinstance(row.get("pricing"), dict) else {}
    if upstream == "openrouter":
        return _positive(pricing.get("prompt")) or 0.0
    return (_positive(pricing.get("input_per_million")) or 0.0) / 1_000_000


def _author(row: Mapping[str, Any], upstream: str, model_id: str) -> str:
    """OpenRouter author, or the CheaperInference provider name, else the model id."""
    if upstream == "openrouter":
        return model_id.split("/")[0]
    return str(row.get("provider") or row.get("owned_by") or model_id).lower()


def _finite_count(value: object) -> int | float | None:
    """A finite, non-negative count, or None when missing or not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(float(value)) and value >= 0 else None
    except OverflowError:
        return None


def _positive(value: object) -> float | None:
    """A positive float, or None when the catalog value is blank or not numeric."""
    # The catalog is read before any paid call, so a hostile price costs nothing yet.
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
    else:
        return None
    return number if number > 0 else None


def _next_call_estimate(rate: tuple[float, ...] | None) -> float | None:
    """A pre-send bound using the higher of the input and cache-write rates."""
    if rate is None:
        return None
    incoming = rate[0]
    if len(rate) > 2:
        incoming = max(incoming, rate[2])
    return CALL_INPUT_BOUND * incoming + CALL_OUTPUT_BOUND * rate[1]


def _call_cost(
    record: Mapping[str, Any], rate: tuple[float, ...] | None
) -> float | None:
    """Reported cost, else the catalog price with cache writes at their own rate.
    None when the price or the token counts are unknown."""
    # A reported zero stands: no recorded call reported one with tokens, and the
    # catalog price would overcount cached calls, which report far less.
    usage = record.get("usage_raw")
    if isinstance(usage, dict) and "cost" in usage and usage["cost"] is not None:
        raw = usage["cost"]
        if isinstance(raw, bool):
            return None
        if isinstance(raw, (int, float)) and math.isfinite(float(raw)) and raw >= 0:
            return float(raw)
        if isinstance(raw, str):
            try:
                number = float(raw)
            except ValueError:
                number = None
            if number is not None and math.isfinite(number) and number >= 0:
                return number
        return None
    if rate is None:
        return None
    prompt = record.get("prompt")
    completion = record.get("completion")
    if (
        isinstance(prompt, bool)
        or isinstance(completion, bool)
        or not isinstance(prompt, int)
        or not isinstance(completion, int)
    ):
        return None
    if prompt <= 0:
        return None
    # Cache writes bill at the write rate; an unreported count takes the bound.
    write_rate = max(rate[0], rate[2]) if len(rate) > 2 else rate[0]
    write = record.get("write")
    if isinstance(write, bool) or not isinstance(write, int):
        write = prompt
    write = min(write, prompt)
    return (prompt - write) * rate[0] + write * write_rate + completion * rate[1]


def _numeric(value: object) -> float:
    """A finite number, or 0 when the field is missing or not finite."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    number = float(value)
    return number if math.isfinite(number) else 0.0


def _text(value: object) -> str | None:
    """A string field, or None when the record left it blank."""
    return value if isinstance(value, str) and value else None


def _redact(text: str, key: str) -> str:
    """Drop the key if a provider error echoes it."""
    return text.replace(key, "[redacted]") if key else text


def _base(upstream: str) -> str:
    """The catalog and chat origin recorded on that provider's upstream row."""
    row = provider_upstream(CredentialProvider(upstream))
    if row is None or not row.api_base:
        raise ValueError(f"{upstream} has no upstream API base")
    return row.api_base.rstrip("/")


def _gateway_unroutable(
    model: str, placement: str, call: int, rep: int, nonce: str
) -> dict[str, Any]:
    """A gateway call that never left, so the paid direct records can still report."""
    return {
        "status": 0,
        "model": model,
        "placement": placement,
        "call": call,
        "rep": rep,
        "nonce": nonce,
        "via": "litellm",
        "error": "model not routable via gateway",
        "usage_raw": {},
    }


if __name__ == "__main__":
    raise SystemExit(main())
