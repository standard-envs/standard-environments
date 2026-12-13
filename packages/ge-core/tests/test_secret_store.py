"""The secret store, the scrubber, and credential materialisation (ticket 101).

Three units, one file, because they are one claim: a credential can be stored
without ever being persisted in plaintext by us, masked out of artifacts
without corrupting them, and turned into exactly the environment Harbor reads.
Splitting them would hide that the middle one is what makes the first two safe.

Nothing here asserts on a real credential. The values are synthetic strings
shaped like the real ones, which is all the code under test can distinguish.
"""

from __future__ import annotations

import asyncio
import base64
import fcntl
import json
import multiprocessing
import os
import stat
from pathlib import Path

import pytest

from ge_cli_core.scrubber import (
    MIN_CREDENTIAL_LENGTH,
    CredentialTooShort,
    Scrubber,
    credential_shape_in,
    fingerprint,
    hint,
    is_sensitive_key,
    scrub,
    scrub_keyed_value,
    scrub_structure,
)
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.credentials.grok_session import GROK_ISSUER
from ge_core.models.credential import (
    PROVIDER_ENV_SURFACE,
    CredentialKind,
    CredentialNotMaterialisable,
    CredentialProvider,
    credential_source_for,
    env_for,
)
from ge_core.models.market import CredentialSource, is_delivery_eligible
from ge_core.ports.secrets import ReservedSecretStore, SecretNotFound, SecretStore


def _hold_reserved_write(root, ref, secret, conn) -> None:
    """Write `secret` at `ref`, pausing inside the store lock before the rename."""
    replace = os.replace

    def replace_on_cue(src, dst, **kwargs) -> None:
        """Report the lock held, then rename once the parent answers."""
        conn.send("holding")
        conn.recv()
        replace(src, dst, **kwargs)

    os.replace = replace_on_cue
    asyncio.run(LocalFileSecretStore(Path(root)).put_at(ref, secret))
    conn.send("written")


def _write_without_waiting(root, ref, secret, conn) -> None:
    """On each true cue, try the write once, raising where the lock would wait."""
    flock = fcntl.flock

    def flock_now(fd, operation) -> None:
        """Take the real lock, refusing instead of waiting on another holder."""
        if operation != fcntl.LOCK_UN:
            operation |= fcntl.LOCK_NB
        flock(fd, operation)

    fcntl.flock = flock_now
    store = LocalFileSecretStore(Path(root))
    while conn.recv():
        try:
            asyncio.run(store.put_at(ref, secret))
        except BlockingIOError:
            conn.send("refused")
        else:
            conn.send("written")


def _reply(conn) -> str:
    """The child's next message, failing within ten seconds rather than hanging."""
    assert conn.poll(10), "the child sent nothing"
    return conn.recv()


#: Shaped like `claude setup-token` output; not one.
FAKE_ANTHROPIC_OAUTH = "sk-ant-oat01-" + "A9x_Kd3" * 8
FAKE_ANTHROPIC_KEY = "sk-ant-api03-" + "Zq7Wm2p" * 8
FAKE_OPENAI_KEY = "sk-proj-" + "Lb4Rt8v" * 7

#: Shaped like `~/.codex/auth.json` with `auth_mode = "chatgpt"` -- the exact
#: file this platform imports, with invented token values.
FAKE_CODEX_AUTH_JSON = json.dumps(
    {
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.c2lnbmF0dXJlXw",
            "access_token": (
                "eyJhbGciOiJSUzI1NiJ9.eyJzY29wZSI6ImZha2UifQ.c2lnbmF0dXJlLXR3bw"
            ),
            "refresh_token": "rt_" + "Qw8Ex2m" * 6,
            "account_id": "00000000-0000-4000-8000-000000000000",
        },
        "auth_mode": "chatgpt",
        "last_refresh": "2026-08-17T00:00:00Z",
    }
)


def test_scrub_structure_masks_composites_keys_and_keyed_values() -> None:
    scrubber = Scrubber([FAKE_CODEX_AUTH_JSON, FAKE_OPENAI_KEY])
    payload = {
        "nested": json.loads(FAKE_CODEX_AUTH_JSON),
        "refresh_token": "opaque-renewable-value",
        FAKE_OPENAI_KEY: {"answer": f"echo {FAKE_OPENAI_KEY}"},
        "score": 1.0,
    }

    scrubbed = scrub_structure(payload, scrubber)

    assert scrubbed["nested"] == "[redacted:credential]"
    assert scrubbed["refresh_token"] == "[redacted:keyed-secret]"
    assert scrubbed["[redacted:openai-api-key]"]["answer"] == (
        "echo [redacted:openai-api-key]"
    )
    assert scrubbed["score"] == 1.0
    assert FAKE_CODEX_AUTH_JSON not in json.dumps(scrubbed)
    assert FAKE_OPENAI_KEY not in json.dumps(scrubbed)


# ── the store ──────────────────────────────────────────────────────────────


def test_satisfies_the_port(tmp_path: Path) -> None:
    assert isinstance(LocalFileSecretStore(tmp_path / "secrets"), SecretStore)
    assert isinstance(LocalFileSecretStore(tmp_path / "secrets"), ReservedSecretStore)


async def test_put_then_get_round_trips(tmp_path: Path) -> None:
    store = LocalFileSecretStore(tmp_path / "secrets")
    ref = await store.put(FAKE_ANTHROPIC_KEY)
    assert await store.get(ref) == FAKE_ANTHROPIC_KEY


async def test_reserved_reference_is_stable_and_atomically_replaceable(
    tmp_path: Path,
) -> None:
    store = LocalFileSecretStore(tmp_path / "secrets")
    ref = store.reference_for("gateway:job-7")

    await store.put_at(ref, "first-secret")
    await store.put_at(ref, "replacement-secret")

    assert ref == store.reference_for("gateway:job-7")
    assert await store.get(ref) == "replacement-secret"


async def test_overlapping_reserved_writes_are_thread_serialized(
    tmp_path: Path,
) -> None:
    store = LocalFileSecretStore(tmp_path / "secrets")
    ref = store.reference_for("gateway:job-7")
    candidates = [f"secret-{index}" for index in range(8)]

    await asyncio.gather(*(store.put_at(ref, secret) for secret in candidates))

    assert await store.get(ref) in candidates
    target = tmp_path / "secrets" / ref.removeprefix("file:")
    assert not target.with_name(f".{target.name}.tmp").exists()


def test_reserved_writes_are_serialized_across_processes(tmp_path: Path) -> None:
    """A write in progress in one process refuses another's until it lands."""
    root = tmp_path / "secrets"
    store = LocalFileSecretStore(root)
    ref = store.reference_for("gateway:job-7")
    target = root / ref.removeprefix("file:")
    # Fork, not spawn: a spawned child spends about 1.1 s importing ge_core.adapters.
    # They fork before any lock exists, so they share only the kernel flock; fcntl
    # already rules out Windows, and on macOS they make only file and pipe calls.
    context = multiprocessing.get_context("fork")
    holder, holder_end = context.Pipe()
    prober, prober_end = context.Pipe()
    processes = [
        context.Process(
            target=_hold_reserved_write,
            args=(str(root), ref, "held-secret", holder_end),
        ),
        context.Process(
            target=_write_without_waiting,
            args=(str(root), ref, "later-secret", prober_end),
        ),
    ]
    for process in processes:
        process.start()
    holder_end.close()
    prober_end.close()
    try:
        assert _reply(holder) == "holding"
        prober.send(True)
        assert _reply(prober) == "refused"
        holder.send(True)
        assert _reply(holder) == "written"
        assert asyncio.run(store.get(ref)) == "held-secret"
        prober.send(True)
        assert _reply(prober) == "written"
        prober.send(False)
        for process in processes:
            process.join(timeout=10)
        assert [process.exitcode for process in processes] == [0, 0]
        assert asyncio.run(store.get(ref)) == "later-secret"
        assert not target.with_name(f".{target.name}.tmp").exists()
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join(timeout=1)


async def test_delete_removes_a_crash_left_reserved_write(tmp_path: Path) -> None:
    store = LocalFileSecretStore(tmp_path / "secrets")
    ref = store.reference_for("gateway:job-7")
    await store.put_at(ref, "completed-secret")
    target = tmp_path / "secrets" / ref.removeprefix("file:")
    pending = target.with_name(f".{target.name}.tmp")
    pending.write_text("crash-left-plaintext", encoding="utf-8")

    await store.delete(ref)

    assert not target.exists()
    assert not pending.exists()


async def test_the_reference_leaks_nothing_about_the_secret(tmp_path: Path) -> None:
    """A `secret_ref` is stored in Postgres and printed in errors.

    Both of those are places the secret must not be, so the reference has to
    be independent of it -- not a prefix, not a truncation, not a hash the
    secret could be confirmed against by anyone holding a guess.
    """
    store = LocalFileSecretStore(tmp_path / "secrets")
    ref = await store.put(FAKE_ANTHROPIC_KEY)

    assert FAKE_ANTHROPIC_KEY not in ref
    for window in range(6, 16):
        assert FAKE_ANTHROPIC_KEY[:window] not in ref
    # Two puts of the same secret produce different references: the reference
    # is not derived from the content at all.
    assert ref != await store.put(FAKE_ANTHROPIC_KEY)


async def test_material_is_owner_only_on_disk(tmp_path: Path) -> None:
    """0600 on the file and 0700 on the directory, whatever the umask.

    `mkdir(mode=)` is masked by the umask, so this is the test that catches a
    refactor to the obvious-looking one-liner.
    """
    root = tmp_path / "secrets"
    store = LocalFileSecretStore(root)
    ref = await store.put(FAKE_ANTHROPIC_KEY)

    assert stat.S_IMODE(os.stat(root).st_mode) == 0o700
    path = root / ref.removeprefix("file:")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


async def test_delete_destroys_the_material_and_is_idempotent(tmp_path: Path) -> None:
    """Revocation destroys the token; the row survives it.

    A revoked credential that still resolves is a revocation nobody performed,
    and the second delete has to succeed because revocation is retried.
    """
    store = LocalFileSecretStore(tmp_path / "secrets")
    ref = await store.put(FAKE_ANTHROPIC_KEY)

    await store.delete(ref)
    with pytest.raises(SecretNotFound):
        await store.get(ref)
    await store.delete(ref)  # no raise


async def test_a_traversal_reference_is_refused_not_sanitised(tmp_path: Path) -> None:
    """`get("../../etc/passwd")` is an arbitrary-file-read if it reaches a join."""
    store = LocalFileSecretStore(tmp_path / "secrets")
    for bad in ("../../etc/passwd", "file:../nope", "", "file:not-hex", "/etc/passwd"):
        with pytest.raises(SecretNotFound):
            await store.get(bad)


# ── the scrubber ───────────────────────────────────────────────────────────


def test_a_short_value_cannot_be_registered() -> None:
    """The SPEC 8.4j floor, at the only point where refusing is cheap."""
    scrubber = Scrubber()
    with pytest.raises(CredentialTooShort) as excinfo:
        scrubber.register("1")
    assert str(MIN_CREDENTIAL_LENGTH) in str(excinfo.value)


def test_a_long_but_uniform_value_cannot_be_registered() -> None:
    """`11111111` clears the length floor and would still wreck artifacts."""
    with pytest.raises(CredentialTooShort):
        Scrubber().register("11111111")


def test_scrubbing_keys_on_shape_not_substring() -> None:
    """The regression for the exact failure SPEC 8.4j documents.

    Harbor's scrubber string-replaces sensitive values everywhere, so a
    credential of `"1"` rewrites every digit in every artifact. Ours refuses
    that credential and masks by shape, so an artifact carrying both a real
    token and an innocent digit comes back with one masked and the other
    intact.
    """
    artifact = (
        '{"reward": 1.0, "n_attempts": 1, '
        f'"env": {{"ANTHROPIC_API_KEY": "{FAKE_ANTHROPIC_KEY}"}}}}'
    )
    masked = scrub(artifact, [FAKE_ANTHROPIC_KEY])

    assert FAKE_ANTHROPIC_KEY not in masked
    assert "[redacted:anthropic-api-key]" in masked
    # The digit survives, and so does everything it is part of.
    assert '"reward": 1.0' in masked
    assert '"n_attempts": 1' in masked


def test_an_unregistered_token_is_still_masked() -> None:
    """An agent that prints its own environment leaks a token we never stored."""
    masked = scrub(f"env dump: OPENAI_API_KEY={FAKE_OPENAI_KEY}")
    assert FAKE_OPENAI_KEY not in masked
    assert "[redacted:openai-api-key]" in masked


def test_a_registered_composite_secret_is_masked_whole() -> None:
    """The regression for the ordering bug, and it is a real leak, not a nit.

    A Codex `auth.json` is a *composite* secret: a JSON document containing two
    JWTs. Masking by shape first rewrote those JWTs, which made the document
    stop matching its own registered value -- so the exact-value pass found
    nothing and the refresh token, the account id, and the structure around
    them survived verbatim. The old version of this test asserted only that the
    JWTs were gone, which is exactly the half that worked.

    Every field is checked, not just the ones a pattern happens to catch.
    """
    masked = scrub(FAKE_CODEX_AUTH_JSON, [FAKE_CODEX_AUTH_JSON])

    assert masked == "[redacted:credential]"
    parsed = json.loads(FAKE_CODEX_AUTH_JSON)
    for value in parsed["tokens"].values():
        assert value not in masked
    # The opaque refresh token in particular: no pattern matches it, so before
    # the fix nothing masked it at all.
    assert "Qw8Ex2m" not in masked
    assert parsed["tokens"]["account_id"] not in masked


def test_a_parsed_registered_composite_is_masked_before_recursion() -> None:
    """JSONB may hold auth.json as an object rather than an encoded string."""
    parsed = json.loads(FAKE_CODEX_AUTH_JSON)
    assert Scrubber([FAKE_CODEX_AUTH_JSON]).scrub_composite(parsed) == (
        "[redacted:credential]"
    )


def test_composite_matching_uses_json_types_not_python_numeric_equality() -> None:
    access_token = json.loads(FAKE_CODEX_AUTH_JSON)["tokens"]["access_token"]
    for registered, numeric in ((True, 1), (False, 0)):
        secret = json.dumps(
            {
                "enabled": registered,
                "tokens": {"access_token": access_token},
            }
        )
        scrubber = Scrubber([secret])

        assert scrubber.scrub_composite(json.loads(secret)) == "[redacted:credential]"
        assert (
            scrubber.scrub_composite(
                {"tokens": {"access_token": access_token}, "enabled": numeric}
            )
            is None
        )


def test_registering_a_noncanonicalisable_composite_still_masks_by_text() -> None:
    """`json.loads` accepts `NaN`; canonical JSON has no form for it.

    Registration must not raise a bare `ValueError` past the
    `CredentialTooShort`/422 path the vault is designed around, and the secret
    must still be masked by its exact text.
    """
    secret = '{"expires": NaN, "refresh_token": "rt_' + "Qw8Ex2m" * 6 + '"}'
    scrubber = Scrubber([secret])

    assert scrubber(f"leaked: {secret}") == "leaked: [redacted:credential]"
    assert scrubber.scrub_composite({"expires": None}) is None


def test_composite_matching_is_skipped_when_no_composite_is_registered() -> None:
    """Ingest walks every node; an unregistered composite must cost nothing."""
    scrubber = Scrubber([FAKE_ANTHROPIC_KEY])
    unserialisable = {"value": object()}

    # A node canonical JSON cannot represent would raise if it were serialised.
    assert scrubber.scrub_composite(unserialisable) is None


def test_sensitive_key_policy_covers_common_and_cloud_credentials() -> None:
    for key in (
        "api_key",
        "vendor_api_key",
        "password",
        "database-password",
        "secret",
        "signing_secret",
        "Authorization",
        "Cookie",
        "Set-Cookie",
        "AWS_SECRET_ACCESS_KEY",
        "aws_session_token",
        "azure_client_secret",
        "google_application_credentials",
        "refreshToken",
        "accessToken",
        "clientSecret",
        "githubToken",
        "APIKey",
        "openAIKey",
        r"refresh\u0054oken",
    ):
        assert is_sensitive_key(key), key
        value = f"opaque-value-for-{key}"
        assert value not in scrub(json.dumps({key: value}))

    for ordinary in (
        "password_policy",
        "secretary",
        "api_keyboard",
        "token_count",
        "bos_token",
        "eos_token",
        "mask_token",
        "pad_token",
        "start_token",
        "stop_token",
        "unk_token",
    ):
        assert not is_sensitive_key(ordinary), ordinary


def test_keyed_markers_do_not_leak_key_material_or_mark_empty_values() -> None:
    hostile_key = f"sk-ant-{'A9x_Kd3' * 8}_token"

    assert scrub_keyed_value(hostile_key, "opaque-renewable-value") == (
        "[redacted:keyed-secret]"
    )
    assert scrub_keyed_value("refreshToken", "") == ""
    assert scrub_keyed_value("refreshToken", "   ") == "   "


def test_keyed_json_with_a_terminal_backslash_stays_valid() -> None:
    artifact = json.dumps({"refreshToken": "opaque\\", "score": 1.01})
    for depth in range(4):
        masked = scrub(artifact)
        decoded = masked
        for _ in range(depth):
            decoded = json.loads(decoded)
        assert json.loads(decoded) == {
            "refreshToken": "[redacted:keyed-secret]",
            "score": 1.01,
        }
        artifact = json.dumps(artifact)


def test_noncanonical_escape_prefix_does_not_hide_later_keyed_json() -> None:
    text = r'\\"prefix {"refresh_token":"opaque-renewable-material"}'

    scrubbed = scrub(text)

    assert "opaque-renewable-material" not in scrubbed
    assert "[redacted:keyed-secret]" in scrubbed


def test_a_json_document_under_an_innocuous_key_is_still_scanned() -> None:
    """Adapters routinely stuff a whole JSON blob into a `data`/`output` field.

    The outer key says nothing, so the scan has to descend into the value
    rather than skipping past it, or the inner keyed credential ships whole.
    """
    artifact = json.dumps({"data": json.dumps({"refresh_token": _REFRESH})})

    masked = scrub(artifact)

    assert _REFRESH not in masked
    assert json.loads(json.loads(masked)["data"]) == {
        "refresh_token": "[redacted:keyed-secret]"
    }


def test_scanning_descends_through_every_encoding_layer_of_a_value() -> None:
    inner = json.dumps({"api_key": _REFRESH})
    artifact = json.dumps({"note": json.dumps({"output": inner})})

    masked = scrub(artifact)

    assert _REFRESH not in masked
    assert json.loads(json.loads(json.loads(masked)["note"])["output"]) == {
        "api_key": "[redacted:keyed-secret]"
    }


def test_registered_composites_are_masked_through_repeated_encoding() -> None:
    """Adapters and shell quoting can each add an escaping layer."""
    double_encoded = json.dumps(json.dumps(FAKE_CODEX_AUTH_JSON))
    shell_escaped = FAKE_CODEX_AUTH_JSON.replace('"', r"\"")
    for artifact in (double_encoded, f"shell --auth '{shell_escaped}'"):
        masked = scrub(artifact, [FAKE_CODEX_AUTH_JSON])
        assert "Qw8Ex2m" not in masked
        assert "00000000-0000" not in masked
        assert "eyJhbGci" not in masked
        assert "[redacted:credential]" in masked


def test_registered_composites_are_masked_beyond_four_encoding_layers() -> None:
    """The search bound comes from the artifact, not an arbitrary depth cap."""
    encoded = FAKE_CODEX_AUTH_JSON
    for depth in range(1, 8):
        encoded = json.dumps(encoded)

        masked = scrub(encoded, [FAKE_CODEX_AUTH_JSON])
        # The mask keeps each layer's quotes, so the text still decodes layer by layer.
        for _ in range(depth):
            masked = json.loads(masked)
        assert masked == "[redacted:credential]"


def test_reusable_scrubber_caches_encoded_forms_for_smaller_artifacts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ge_cli_core.scrubber as scrubber_module

    calls = 0
    original = scrubber_module._encoded_secret_forms

    def counted(
        secret: str, *, max_length: int, max_depth: int | None = None
    ) -> tuple[str, ...]:
        """Count the build, then build as usual."""
        nonlocal calls
        calls += 1
        return original(secret, max_length=max_length, max_depth=max_depth)

    monkeypatch.setattr(scrubber_module, "_encoded_secret_forms", counted)
    reusable = Scrubber([FAKE_CODEX_AUTH_JSON])
    reusable(f"prefix {FAKE_CODEX_AUTH_JSON} suffix")
    reusable(FAKE_CODEX_AUTH_JSON)

    assert calls == 1


def test_encoded_form_search_stops_when_the_next_form_cannot_fit() -> None:
    """A large ordinary artifact must not cause unbounded form generation."""
    artifact = "ordinary diagnostic output\n" * 10_000
    assert scrub(artifact, [FAKE_CODEX_AUTH_JSON]) == artifact


def test_an_unregistered_blob_still_has_its_jwts_masked() -> None:
    """The shape pass is what catches a credential the vault never saw."""
    masked = scrub(FAKE_CODEX_AUTH_JSON)
    assert "eyJhbGciOiJSUzI1NiJ9" not in masked
    assert "[redacted:oauth-jwt]" in masked


def test_a_registered_secret_keeps_its_specific_label() -> None:
    """Running exact values first must not cost the shape's name.

    `[redacted:anthropic-api-key]` is diagnosable in a log; a generic marker on
    every masked value is not, and losing that would be a real cost of the
    ordering fix rather than a free one.
    """
    assert scrub(FAKE_ANTHROPIC_KEY, [FAKE_ANTHROPIC_KEY]) == (
        "[redacted:anthropic-api-key]"
    )


def test_a_secret_containing_another_is_masked_as_the_whole():
    """Longest-first, so a document is not shredded around a nested token.

    Both an `auth.json` and the access token inside it can be registered
    separately (the import does exactly that when a file carries both an OAuth
    bundle and an API key). Masking the short one first would leave the
    document's structure with a hole in it rather than removing the document.
    """
    inner = "sk-ant-api03-" + "Zq7Wm2p" * 8
    outer = f'{{"key": "{inner}", "note": "wrapper"}}'
    assert scrub(outer, [inner, outer]) == "[redacted:credential]"


def test_the_most_specific_shape_wins() -> None:
    """`sk-ant-oat01-...` is an OAuth token, not a generic Anthropic key."""
    assert "[redacted:anthropic-oauth]" in scrub(FAKE_ANTHROPIC_OAUTH)


def test_a_scrubber_masks_every_registered_secret() -> None:
    scrubber = Scrubber([FAKE_ANTHROPIC_KEY, FAKE_OPENAI_KEY])
    masked = scrubber(f"{FAKE_ANTHROPIC_KEY} and {FAKE_OPENAI_KEY}")
    assert FAKE_ANTHROPIC_KEY not in masked
    assert FAKE_OPENAI_KEY not in masked
    assert len(scrubber) == 2


def test_fingerprints_are_salted_stable_and_not_reversible() -> None:
    salt = "test-salt"
    printed = fingerprint(FAKE_ANTHROPIC_KEY, salt=salt)

    assert printed == fingerprint(FAKE_ANTHROPIC_KEY, salt=salt)
    assert printed != fingerprint(FAKE_ANTHROPIC_KEY, salt="other-salt")
    assert printed != fingerprint(FAKE_OPENAI_KEY, salt=salt)
    # Nothing of the secret survives into the fingerprint.
    for window in range(4, 20):
        assert FAKE_ANTHROPIC_KEY[:window] not in printed
        assert FAKE_ANTHROPIC_KEY[-window:] not in printed


def test_the_hint_is_recognisable_without_being_usable() -> None:
    """OpenRouter-style: enough to pick a key out of three, not enough to use."""
    shown = hint(FAKE_ANTHROPIC_KEY)
    assert shown.startswith("sk-ant-")
    assert shown.endswith(FAKE_ANTHROPIC_KEY[-4:])
    assert len(shown) < 16
    # A whole auth.json has no useful prefix to show, so it is named instead.
    assert hint(FAKE_CODEX_AUTH_JSON) == "auth.json"


# ── materialisation ────────────────────────────────────────────────────────


def test_anthropic_oauth_uses_the_token_without_a_short_force_flag() -> None:
    """R24's primary path, and the acceptance criterion in the ticket.

    Pinned Harbor uses the OAuth token when no API key is present. The runner
    removes that key, so emitting CLAUDE_FORCE_OAUTH=1 is redundant and would
    make Harbor scrub every digit 1 from captured result files.
    """
    material = env_for(
        CredentialProvider.ANTHROPIC,
        CredentialKind.OAUTH_SUBSCRIPTION,
        FAKE_ANTHROPIC_OAUTH,
    )

    assert material.env["CLAUDE_CODE_OAUTH_TOKEN"] == FAKE_ANTHROPIC_OAUTH
    assert "CLAUDE_FORCE_OAUTH" not in material.env
    assert "ANTHROPIC_API_KEY" in material.unset
    assert "CLAUDE_FORCE_OAUTH" in material.unset
    assert material.source is CredentialSource.BYO_OAUTH


def test_applying_a_credential_removes_an_inherited_api_key() -> None:
    """The hazard is layer 1, not the caller: an exported key in the shell."""
    inherited = {"PATH": "/usr/bin", "ANTHROPIC_API_KEY": "sk-ant-inherited-from-shell"}
    material = env_for(
        CredentialProvider.ANTHROPIC,
        CredentialKind.OAUTH_SUBSCRIPTION,
        FAKE_ANTHROPIC_OAUTH,
    )

    composed = material.apply(inherited)

    assert "ANTHROPIC_API_KEY" not in composed
    assert composed["CLAUDE_CODE_OAUTH_TOKEN"] == FAKE_ANTHROPIC_OAUTH
    assert composed["PATH"] == "/usr/bin"  # untouched


def test_codex_oauth_travels_in_the_encodings_its_consumers_read() -> None:
    """The agent wants a file, the apex verifier wants it inline.

    `CODEX_AUTH_JSON_B64` is declared in the corpus's own `[verifier.env]`, so
    matching that name is a contract with 480 bundles rather than a naming
    preference.
    """
    material = env_for(
        CredentialProvider.OPENAI,
        CredentialKind.OAUTH_SUBSCRIPTION,
        FAKE_CODEX_AUTH_JSON,
    )

    assert material.env["CODEX_AUTH_JSON"] == FAKE_CODEX_AUTH_JSON
    decoded = base64.b64decode(material.env["CODEX_AUTH_JSON_B64"]).decode()
    assert decoded == FAKE_CODEX_AUTH_JSON
    assert "CODEX_FORCE_AUTH_JSON" not in material.env
    assert "CODEX_FORCE_AUTH_JSON" in material.unset
    assert "OPENAI_API_KEY" in material.unset


def test_the_codex_access_token_is_never_set_because_it_breaks_the_judge() -> None:
    """The regression for a defect this mapping shipped with.

    rewardkit branches on `CODEX_ACCESS_TOKEN`'s presence
    (`rewardkit/agents.py:218-225`) into `codex login --with-access-token`,
    which a ChatGPT Plus/Pro subscription rejects. Unset, it returns early and
    uses the login cache the task harness seeds from `CODEX_AUTH_JSON` -- the
    documented subscription path, and the one that scored oracle 1.0.

    **The two halves of this mapping made the failure certain rather than
    merely possible**: because it also unsets `OPENAI_API_KEY`, the branch
    `access_token and (not api_key or ...)` could only ever take the first arm.
    So the assertion is on both facts together, not on the token alone.

    The earlier version of this test asserted the token *was* set, with a
    docstring reasoning that "supplying it when we can read it costs nothing".
    It cost the entire judge. Verified three ways sharing no code: a run
    without it scored 1.0 across 8 criteria, a run with it died on `codex
    login` exit 1, and rewardkit's branch says why.
    """
    material = env_for(
        CredentialProvider.OPENAI,
        CredentialKind.OAUTH_SUBSCRIPTION,
        FAKE_CODEX_AUTH_JSON,
    )

    assert "CODEX_ACCESS_TOKEN" not in material.env
    assert "OPENAI_API_KEY" in material.unset
    # And it is actively removed, not merely omitted: an inherited value from
    # the operator's shell would take the same broken branch.
    assert "CODEX_ACCESS_TOKEN" in material.unset

    composed = material.apply({"CODEX_ACCESS_TOKEN": "inherited-from-the-shell"})
    assert "CODEX_ACCESS_TOKEN" not in composed


def test_an_unparseable_codex_blob_is_passed_through_unread() -> None:
    """We never parse the blob, so an unparseable one is not a special case.

    This test used to assert `"CODEX_ACCESS_TOKEN" not in material.env` and was
    renamed because that assertion became vacuous: `_codex_access_token` was
    deleted (it set a variable that broke the judge), so the absence now holds
    for a parseable blob, an unparseable one, and the empty string alike. It
    could no longer distinguish the case it was named for.

    What "still usable" means now is the stronger property: the blob travels
    verbatim in every encoding its consumers read, and nothing in our code
    inspects it. Harbor's codex agent is the only thing that parses it, so a
    file we cannot read is still a file it might.
    """

    blob = "not json at all"
    material = env_for(
        CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION, blob
    )

    assert material.env["CODEX_AUTH_JSON"] == blob
    assert base64.b64decode(material.env["CODEX_AUTH_JSON_B64"]).decode() == blob
    # No derived variable: nothing here read the blob to produce one.
    # The exact variable set, not a filtered generator: every key this branch
    # produces contains "AUTH_JSON", so a filtered `any()` is empty and always
    # passes -- which is the same vacuity the rename was meant to remove.
    assert set(material.env) == {
        "CODEX_AUTH_JSON",
        "CODEX_AUTH_JSON_B64",
    }


def test_api_keys_map_to_their_provider_variables() -> None:
    anthropic = env_for(
        CredentialProvider.ANTHROPIC, CredentialKind.API_KEY, FAKE_ANTHROPIC_KEY
    )
    assert anthropic.env == {"ANTHROPIC_API_KEY": FAKE_ANTHROPIC_KEY}
    assert anthropic.source is CredentialSource.BYO_API_KEY

    openai = env_for(CredentialProvider.OPENAI, CredentialKind.API_KEY, FAKE_OPENAI_KEY)
    assert openai.env == {"OPENAI_API_KEY": FAKE_OPENAI_KEY}

    google = env_for(
        CredentialProvider.GOOGLE, CredentialKind.API_KEY, "AIza" + "b" * 35
    )
    # Both names: the SDK generations split them and the apex verifier env
    # declares both, so setting one is a coin flip.
    assert set(google.env) == {"GOOGLE_API_KEY", "GEMINI_API_KEY"}


def test_an_unresearched_pair_refuses_by_name() -> None:
    """Gemini's subscription terms are unresearched (SPEC 5.3c).

    Storing the assertion is fine; running on a guess about someone else's
    licence is not. The refusal names the pair so 102 can render it as
    `unknown` rather than as a mystery failure inside a container.
    """
    with pytest.raises(CredentialNotMaterialisable) as excinfo:
        env_for(CredentialProvider.GOOGLE, CredentialKind.OAUTH_SUBSCRIPTION, "x" * 40)
    assert "google/oauth_subscription" in str(excinfo.value)


#: A pair whose mapping parses its secret as a file gets one it accepts; every other
#: pair takes an opaque token.
SAMPLE_SECRETS = {
    (CredentialProvider.XAI, CredentialKind.OAUTH_SUBSCRIPTION): json.dumps(
        {
            f"{GROK_ISSUER}::client": {
                "key": "x" * 40,
                "oidc_client_id": "client",
                "oidc_issuer": GROK_ISSUER,
            }
        }
    ),
}


def test_every_variable_a_mapping_touches_is_declared() -> None:
    """`PROVIDER_ENV_SURFACE` is what makes "no API key in the child env" checkable.

    A mapping that reaches a variable outside the declared surface is a
    variable no test asserts the absence of, which is how a credential leaks
    into a run nobody expected it in.
    """
    for provider in CredentialProvider:
        for kind in CredentialKind:
            secret = SAMPLE_SECRETS.get((provider, kind), "x" * 40)
            try:
                material = env_for(provider, kind, secret)
            except CredentialNotMaterialisable:
                continue
            assert set(material.env) <= PROVIDER_ENV_SURFACE
            assert material.unset <= PROVIDER_ENV_SURFACE


#: The kinds `env_for` materialises: it refuses an admin key (billing only) and an API
#: proxy key (gateway only), as `test_credential.py`'s admin-key and proxy tests pin.
RUN_KINDS = [
    kind
    for kind in CredentialKind
    if kind not in {CredentialKind.ADMIN_KEY, CredentialKind.API_PROXY}
]


@pytest.mark.parametrize("kind", RUN_KINDS)
def test_openai_roles_delete_a_contributed_codex_home(kind: CredentialKind) -> None:
    material = env_for(CredentialProvider.OPENAI, kind, "x" * 40)

    assert "CODEX_HOME" in PROVIDER_ENV_SURFACE
    assert "CODEX_HOME" in material.unset


@pytest.mark.parametrize("kind", RUN_KINDS)
def test_non_codex_roles_preserve_a_contributed_codex_home(
    kind: CredentialKind,
) -> None:
    material = env_for(CredentialProvider.ANTHROPIC, kind, "x" * 40)

    assert "CODEX_HOME" not in material.unset


def test_every_vault_credential_maps_to_a_deliverable_tier() -> None:
    """The 2026-08-26 ruling, stated as a test rather than as prose.

    Every `CredentialKind` the vault can hold maps to a *recorded* source, so
    every one of them is deliverable. Running against a contributor's own
    credential is the product -- "share the wealth, combine resources" -- and
    the previous rule refused to deliver exactly the runs §5.3c exists to make
    cheap.

    Asserted over the whole enum rather than the two tiers named today, so a
    third `CredentialKind` added later has to be a decision: either it maps to
    a recorded source and this stays green, or someone has to come here and say
    why it does not.
    """
    for kind in CredentialKind:
        source = credential_source_for(kind)
        assert source is not CredentialSource.UNKNOWN, (
            f"{kind} maps to unrecorded provenance, which is never deliverable"
        )
        assert is_delivery_eligible(source)


def test_credential_shape_in_passes_selectors_and_catches_tokens() -> None:
    """The value-side guard for the non-secret job env channel.

    Precision matters in both directions here. Too loose and it refuses
    `openai/gpt-5-mini`, a log level, or a file path -- and a check that blocks
    ordinary use is a check somebody switches off. Too tight and renaming a
    variable smuggles a token into a jsonb-adjacent column that survives in
    `pg_dump`.
    """
    for benign in ("codex", "openai/gpt-5-mini", "INFO", "/tmp/out", "1", "true"):
        assert credential_shape_in(benign) is None

    assert credential_shape_in(FAKE_ANTHROPIC_KEY) == "anthropic-api-key"
    assert credential_shape_in(FAKE_ANTHROPIC_OAUTH) == "anthropic-oauth"
    # An auth.json is not itself token-shaped -- it is a JSON document -- but
    # the JWTs inside it are, which is what makes pasting one detectable.
    assert credential_shape_in(FAKE_CODEX_AUTH_JSON) == "oauth-jwt"


def test_shared_provider_shape_policy_covers_non_oauth_credentials() -> None:
    private_key_body = "g" * 40
    private_key = (
        f"-----BEGIN PRIVATE KEY-----\n{private_key_body}\n-----END PRIVATE KEY-----"
    )
    cases = {
        "github-token": "ghp_" + "c" * 36,
        "huggingface-token": "hf_" + "Kq3Zr8Tn" * 5,
        "aws-access-key": "AKIAIOSFODNN7EXAMPLE",
        "bearer": "Bearer " + "f" * 40,
        "private-key": private_key,
    }
    for expected, value in cases.items():
        assert credential_shape_in(value) == expected
        assert value not in scrub(value)
        assert f"[redacted:{expected}]" in scrub(value)


def test_bearer_scheme_is_ascii_case_insensitive() -> None:
    token = "m" * 40
    for scheme in ("Bearer", "bearer", "bEaReR", "BEARER"):
        artifact = f"Authorization: {scheme} {token}"
        assert token not in scrub(artifact)
        assert "[redacted:bearer]" in scrub(artifact)


# --- key-shaped redaction (ticket 020) ------------------------------------
#
# The shape pass masks what *looks* like a credential. An opaque refresh token
# looks like nothing -- `rt_live_9f8e…` is one vendor's convention, not a
# standard -- so no pattern can catch it without also redacting half of every
# legitimate payload. What it does have is a NAME: it arrives under a key that
# says what it is.

_REAL_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ"
    ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
_REFRESH = "rt_live_9f8e7d6c5b4a32100987654321abcdef"


def test_a_refresh_token_is_masked_by_its_key_not_its_shape() -> None:
    """The long-lived half of a codex blob, which no pattern can recognise.

    This is the dangerous one: an access token expires within the hour, a
    refresh token mints new ones until someone revokes it. The shape pass
    masked the JWT and left this beside it verbatim.
    """
    import json

    from ge_cli_core.scrubber import scrub

    blob = json.dumps(
        {"tokens": {"access_token": _REAL_JWT, "refresh_token": _REFRESH}}
    )
    masked = scrub(f"the agent echoed its environment: {blob}")

    assert _REAL_JWT not in masked, "the shape pass already covered this"
    assert _REFRESH not in masked, "an opaque refresh token has a key, not a shape"


def test_key_redaction_survives_whitespace_and_nesting() -> None:
    """Pretty-printed and deeply nested payloads are the normal case.

    An agent echoing `cat auth.json` produces indented JSON, and Harbor wraps
    tool results several levels deep before anything reaches an artifact.
    """
    import json

    from ge_cli_core.scrubber import scrub

    nested = json.dumps(
        {"result": {"stdout": {"tokens": {"refresh_token": _REFRESH}}}}, indent=2
    )
    assert _REFRESH not in scrub(nested)


def test_key_redaction_survives_shell_and_double_json_escaping() -> None:
    """Unregistered opaque values still have their credential-bearing key."""
    blob = json.dumps(
        {"tokens": {"refresh_token": _REFRESH, "account_id": "acct_not_real_884412"}}
    )
    shell_escaped = blob.replace('"', r"\"")
    double_encoded = json.dumps(json.dumps(blob))
    for artifact in (f"command --auth '{shell_escaped}'", double_encoded):
        masked = scrub(artifact)
        assert _REFRESH not in masked
        assert "acct_not_real_884412" not in masked
        assert "[redacted:keyed-secret]" in masked


def test_key_policy_decodes_unicode_escapes_and_covers_provider_aliases() -> None:
    opaque = "opaque-renewable-material-4f72c9a8"
    aliases = (
        "github_pat",
        "GITHUB_TOKEN",
        "oauth_token",
        "ssh_private_key",
        "vendor_private_key",
        "vendor_token",
    )
    for key in aliases:
        escaped = "".join(f"\\u{ord(char):04x}" for char in key)
        artifact = f'{{"{escaped}": "{opaque}"}}'
        masked = scrub(artifact)
        assert opaque not in masked, key
        assert "[redacted:keyed-" in masked


def test_key_normalization_is_ascii_only_for_literal_and_escaped_unicode() -> None:
    from ge_cli_core.scrubber import is_sensitive_key

    # This is the same explicit contract asserted in the JavaScript suite:
    # JSON escapes decode, ASCII A-Z folds, and non-ASCII characters delimit.
    for literal, escaped in (
        ("paßword", r"pa\u00dfword"),
        ("ſecret", r"\u017fecret"),
    ):
        assert not is_sensitive_key(literal)
        assert not is_sensitive_key(escaped)


def test_key_redaction_does_not_eat_ordinary_prose() -> None:
    """The failure mode to avoid: redacting text that merely mentions a key.

    A trajectory that discusses `refresh_token` -- an agent reading vendor docs,
    a rubric describing an auth flow -- must survive intact. Only a value bound
    to the key by JSON syntax is a secret.
    """
    from ge_cli_core.scrubber import scrub

    prose = "The API returns a refresh_token which you exchange for an access token."
    assert scrub(prose) == prose


def test_structured_key_redaction_replaces_strings_but_not_numbers() -> None:
    """The structured ingest path keeps JSON keys and numeric values intact."""
    from ge_cli_core.scrubber import scrub_keyed_value

    assert scrub_keyed_value("refresh_token", _REFRESH) == "[redacted:keyed-secret]"
    assert scrub_keyed_value("account_id", "acct_884412_not_a_real_one") == (
        "[redacted:keyed-secret]"
    )
    assert scrub_keyed_value("refresh_token", "short") == "[redacted:keyed-secret]"
    assert scrub_keyed_value("score", "1.01") == "1.01"
