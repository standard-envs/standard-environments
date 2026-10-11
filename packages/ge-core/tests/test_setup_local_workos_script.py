"""Exercise the two-file WorkOS setup with local env files and synthetic keys."""

from __future__ import annotations

import argparse
import importlib.util
import os
import stat
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts/setup_local_workos.py"
CLIENT = "client_synthetic123"
KEY = "sk_test_synthetic_key"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """Load the helper against a checkout with representative existing settings."""
    spec = importlib.util.spec_from_file_location("setup_local_workos", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "REPO_ROOT", tmp_path)
    for name in list(os.environ):
        if name.upper().startswith(("GE_", "WORKOS_", "NEXT_PUBLIC_")):
            monkeypatch.delenv(name)
    (tmp_path / "web").mkdir()
    (tmp_path / ".env").write_text(
        "# Owner-supplied infrastructure\n"
        "GE_ENVIRONMENT_NAME=local\n"
        "GE_IDENTITY__BACKEND=dev_header\n"
        "GE_API_DATABASE_URL=postgresql+asyncpg://iam%40project.iam@/ge\n"
        "GE_SECRETS__BACKEND=kms\n"
        "GE_SECRETS__KMS_KEY=projects/p/locations/l/keyRings/r/cryptoKeys/k\n"
        "GE_SECRETS__VAULT_BUCKET=synthetic-vault\n"
    )
    return module


def args(**updates):
    """Return CLI arguments without placing a secret in the argument vector."""
    return argparse.Namespace(
        **{
            "client_id": CLIENT,
            "key_file": None,
            "owner_api_key": False,
            "check": False,
            "web_origin": "http://localhost:3000",
            "api_origin": "http://localhost:8001",
        }
        | updates
    )


def test_setup_and_check_preserve_infrastructure_and_hide_values(setup, capsys):
    """Both consumers receive matching private auth config and no logged secrets."""
    root = setup.REPO_ROOT / ".env"
    before = root.read_text()
    setup.configure(args())
    source, backend = setup.read_env(root)
    web_path = setup.REPO_ROOT / "web/.env.local"
    _, web = setup.read_env(web_path)
    assert before.split("GE_API_DATABASE_URL=")[1] in source
    assert backend["GE_IDENTITY__BACKEND"] == "oidc"
    assert backend["GE_IDENTITY__WORKOS_CLIENT_ID"] == CLIENT
    assert "WORKOS_API_KEY" not in backend
    assert web["WORKOS_API_KEY"] == ""
    assert len(web["WORKOS_COOKIE_PASSWORD"]) >= 32
    assert (
        web["NEXT_PUBLIC_WORKOS_REDIRECT_URI"] == "http://localhost:3000/auth/callback"
    )
    for path in (root, web_path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    setup.configure(args(check=True))
    output = capsys.readouterr()
    assert KEY not in output.out + output.err
    assert web["WORKOS_COOKIE_PASSWORD"] not in output.out + output.err


def test_repeat_setup_preserves_cookie_secret(setup):
    """Running setup again does not invalidate the developer's existing session."""
    setup.configure(args())
    path = setup.REPO_ROOT / "web/.env.local"
    before = path.read_text()
    setup.configure(args())
    assert path.read_text() == before


@pytest.mark.parametrize("file", [".env", "web/.env.local"])
def test_symlink_refusal_leaves_shared_file_untouched(setup, file):
    """An isolated lane cannot modify a shared env through a symlink."""
    target = setup.REPO_ROOT / "shared-env"
    target.write_text("PRIVATE=synthetic\n")
    path = setup.REPO_ROOT / file
    path.unlink(missing_ok=True)
    path.symlink_to(target)
    with pytest.raises(setup.SetupError, match="symlink"):
        setup.configure(args())
    assert target.read_text() == "PRIVATE=synthetic\n"


def test_client_mismatch_refuses_before_writing(setup):
    """Existing identities cannot silently move to another WorkOS application."""
    setup.configure(args())
    root = setup.REPO_ROOT / ".env"
    before = root.read_text()
    with pytest.raises(setup.SetupError, match="client differs"):
        setup.configure(args(client_id="client_other"))
    assert root.read_text() == before


@pytest.mark.parametrize(
    "setting", ["GE_ENVIRONMENT_NAME=production", "GE_API_DATABASE_URL="]
)
def test_incomplete_or_hosted_config_is_not_modified(setup, setting):
    """Refused onboarding keeps both consumers' existing configuration intact."""
    path = setup.REPO_ROOT / ".env"
    key = setting.split("=")[0]
    original = path.read_text()
    lines = original.splitlines()
    path.write_text(
        "\n".join(setting if line.startswith(key + "=") else line for line in lines)
        + "\n"
    )
    before = path.read_text()
    with pytest.raises(setup.SetupError):
        setup.configure(args())
    assert path.read_text() == before
    assert not (setup.REPO_ROOT / "web/.env.local").exists()


def test_partial_write_rolls_back_and_removes_temporary_secrets(setup, monkeypatch):
    """A failed second replacement restores the first file and its permissions."""
    path = setup.REPO_ROOT / ".env"
    path.chmod(0o640)
    before = path.read_text()
    real_replace = setup.os.replace
    calls = 0

    def fail_second(source, target):
        """Simulate a filesystem refusing the second env-file replacement."""
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("synthetic failure")
        real_replace(source, target)

    monkeypatch.setattr(setup.os, "replace", fail_second)
    with pytest.raises(OSError):
        setup.configure(args())
    assert path.read_text() == before
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert not (setup.REPO_ROOT / "web/.env.local").exists()
    assert not list(setup.REPO_ROOT.rglob(".env.bak-workos-*"))


@pytest.mark.parametrize("change", ["edit", "delete", "symlink"])
def test_rollback_preserves_a_concurrent_root_change(setup, monkeypatch, change):
    """Rollback cannot discard an editor's save or replace a changed destination."""
    root = setup.REPO_ROOT / ".env"
    target = setup.REPO_ROOT / "other-env"
    target.write_text("INFRA_EDIT=preserved\n")
    real_replace = setup.os.replace
    calls = 0
    changed = b""

    def fail_after_an_external_change(source, destination):
        """Change the replaced root just before the web replacement fails."""
        nonlocal calls, changed
        calls += 1
        if calls == 2:
            if change == "edit":
                root.write_text(root.read_text() + "INFRA_EDIT=preserved\n")
                changed = root.read_bytes()
            else:
                root.unlink()
                if change == "symlink":
                    root.symlink_to(target)
            raise OSError("synthetic second-file failure")
        real_replace(source, destination)

    monkeypatch.setattr(setup.os, "replace", fail_after_an_external_change)
    with pytest.raises(OSError):
        setup.configure(args())
    if change == "edit":
        assert root.read_bytes() == changed
    elif change == "delete":
        assert not root.exists()
    else:
        assert root.is_symlink()
        assert root.resolve() == target
    assert target.read_text() == "INFRA_EDIT=preserved\n"
    assert not (setup.REPO_ROOT / "web/.env.local").exists()
    assert not list(setup.REPO_ROOT.rglob(".env.bak-workos-*"))


def test_environment_override_is_reported_without_value(setup, monkeypatch, capsys):
    """Exported stale auth selection is refused and never echoed."""
    monkeypatch.setenv("GE_IDENTITY__BACKEND", "dev_header-secret-shaped")
    monkeypatch.setattr(setup.sys, "argv", [str(SCRIPT), "--client-id", CLIENT])
    assert setup.main() == 2
    output = capsys.readouterr()
    assert "GE_IDENTITY__BACKEND" in output.err
    assert "dev_header-secret-shaped" not in output.err
    assert KEY not in output.err
    assert not (setup.REPO_ROOT / "web/.env.local").exists()


def test_key_file_requires_private_permissions(setup, monkeypatch):
    """The helper reads owner-supplied keys only from a private regular file."""
    monkeypatch.delenv("WORKOS_API_KEY", raising=False)
    path = setup.REPO_ROOT / "key"
    path.write_text(KEY + "\n")
    path.chmod(0o644)
    with pytest.raises(setup.SetupError, match="private regular file"):
        setup.configure(args(key_file=path, owner_api_key=True))
    path.chmod(0o600)
    setup.configure(args(key_file=path, owner_api_key=True))
    _, web = setup.read_env(setup.REPO_ROOT / "web/.env.local")
    assert web["WORKOS_API_KEY"] == KEY


@pytest.mark.parametrize(
    "origin",
    [
        "https://example.com",
        "http://localhost:3000/path",
        "http://user:secret@localhost:3000",
        "http://localhost:0",
        "http://localhost:99999",
    ],
)
def test_nonlocal_or_invalid_origin_refuses_without_exposure(setup, origin):
    """Setup accepts only origins that fit the local authentication contract."""
    with pytest.raises(setup.SetupError) as error:
        setup.configure(args(web_origin=origin))
    assert origin not in str(error.value)
    assert KEY not in str(error.value)


def test_custom_ports_and_dotenv_escaping(setup):
    """Custom worktree ports work while unrelated quoted env contents survive."""
    root = setup.REPO_ROOT / ".env"
    with root.open("a") as handle:
        handle.write("OTHER='owner \\'quoted\\' value'\n")
    setup.configure(
        args(web_origin="http://localhost:3117/", api_origin="http://127.0.0.1:8117")
    )
    _, backend = setup.read_env(root)
    _, web = setup.read_env(setup.REPO_ROOT / "web/.env.local")
    assert backend["OTHER"] == "owner 'quoted' value"
    assert web["GE_WEB_ORIGIN"] == "http://localhost:3117"
    # Codex (PR 817): the API names the web origin to an analysis job, so it reads it too.
    assert backend["GE_WEB_ORIGIN"] == "http://localhost:3117"
    assert web["GE_API_INTERNAL_URL"] == "http://127.0.0.1:8117"


@pytest.mark.parametrize(
    "assignment", ["GE_API_DATABASE_URL=duplicate\n", "MALFORMED='unclosed\n"]
)
def test_bad_env_is_refused(setup, assignment):
    """Malformed or duplicate assignments cannot be rewritten ambiguously."""
    path = setup.REPO_ROOT / ".env"
    with path.open("a") as handle:
        handle.write(assignment)
    before = path.read_text()
    with pytest.raises(setup.SetupError):
        setup.configure(args())
    assert path.read_text() == before


def test_generated_backend_config_loads_in_application_settings(setup):
    """The written backend env selects the application's actual OIDC settings."""
    from ge_api.settings import ApiSettings
    from ge_core.adapters.oidc_identity import workos_provider
    from ge_core.config import Settings

    setup.configure(args())
    path = setup.REPO_ROOT / ".env"
    shared = Settings(_env_file=path)  # type: ignore[call-arg]
    api = ApiSettings(_env_file=path)  # type: ignore[call-arg]
    assert shared.identity.backend.value == "oidc"
    assert shared.identity.workos_client_id == CLIENT
    assert shared.identity.oidc_issuer == setup.workos_issuer(CLIENT)
    assert CLIENT in workos_provider(shared.identity)
    assert api.required_database_url() == "postgresql+asyncpg://iam%40project.iam@/ge"


def test_setup_uses_the_hosted_client_specific_issuer(setup):
    """WorkOS JWT validation and identity namespaces match the hosted application."""
    setup.configure(args())
    _, backend = setup.read_env(setup.REPO_ROOT / ".env")
    assert backend["GE_IDENTITY__OIDC_ISSUER"] == (
        f"https://api.workos.com/user_management/{CLIENT}"
    )


def test_different_existing_issuer_is_not_overwritten(setup):
    """Setup refuses to move identities between existing issuer namespaces."""
    path = setup.REPO_ROOT / ".env"
    with path.open("a") as handle:
        handle.write("GE_IDENTITY__OIDC_ISSUER=https://api.workos.com/\n")
    before = path.read_text()
    with pytest.raises(setup.SetupError, match="issuer differs"):
        setup.configure(args())
    assert path.read_text() == before


def test_secret_staging_files_are_ignored_and_private(setup):
    """An interrupted setup cannot leave a git-visible staging file with a key."""
    import subprocess

    path = setup.stage(setup.REPO_ROOT / ".env", f"WORKOS_API_KEY={KEY}\n")
    try:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        result = subprocess.run(
            ["git", "-C", str(SCRIPT.parents[1]), "check-ignore", "--quiet", path.name],
            check=False,
        )
        assert result.returncode == 0
    finally:
        path.unlink()


@pytest.mark.parametrize(
    ("supplied", "expected"),
    [
        ("http://LOCALHOST:3000", "http://localhost:3000"),
        ("http://localhost:80/", "http://localhost"),
        ("http://127.0.0.1:3117/", "http://127.0.0.1:3117"),
    ],
)
def test_origin_matches_url_canonicalization(setup, supplied, expected):
    """Helper origins match the URL parser used by the web auth handlers."""
    assert setup.origin(supplied) == expected


@pytest.mark.parametrize("suffix", ["?", "#", "?query", "#fragment"])
def test_origin_rejects_query_or_fragment_delimiters(setup, suffix):
    """An origin cannot append callback paths behind query or fragment markers."""
    with pytest.raises(setup.SetupError):
        setup.origin("http://localhost:3000" + suffix)


@pytest.mark.parametrize(
    ("file", "old", "replacement", "message"),
    [
        (".env", "", "chmod", "permissions"),
        ("web/.env.local", "", "delete", "Create"),
        ("web/.env.local", CLIENT, "client_other", "client IDs must match"),
        (
            ".env",
            f"https://api.workos.com/user_management/{CLIENT}",
            "https://api.workos.com/",
            "issuer",
        ),
        ("web/.env.local", "WORKOS_COOKIE_PASSWORD=", "short-cookie", "at least 32"),
        ("web/.env.local", "/auth/callback", "/wrong-callback", "Callback"),
        (
            "web/.env.local",
            "WORKOS_API_KEY=''",
            "WORKOS_API_KEY='sk_live_synthetic'",
            "public client",
        ),
    ],
)
def test_check_refuses_inconsistent_config_without_writing(
    setup, file, old, replacement, message
):
    """The verification command catches broken auth settings and stays read-only."""
    setup.configure(args())
    path = setup.REPO_ROOT / file
    if replacement == "chmod":
        path.chmod(0o644)
    elif replacement == "delete":
        path.unlink()
    elif replacement == "short-cookie":
        path.write_text(
            setup.render(path.read_text(), {"WORKOS_COOKIE_PASSWORD": "short"})
        )
    else:
        path.write_text(path.read_text().replace(old, replacement))
    paths = [setup.REPO_ROOT / ".env", setup.REPO_ROOT / "web/.env.local"]
    before = [
        (p.read_bytes(), stat.S_IMODE(p.stat().st_mode)) if p.exists() else None
        for p in paths
    ]
    with pytest.raises(setup.SetupError, match=message):
        setup.configure(args(check=True))
    after = [
        (p.read_bytes(), stat.S_IMODE(p.stat().st_mode)) if p.exists() else None
        for p in paths
    ]
    assert after == before


def test_symlinked_web_directory_is_not_modified(setup):
    """Setup cannot write auth secrets through a shared web-directory symlink."""
    web = setup.REPO_ROOT / "web"
    shared = setup.REPO_ROOT / "shared-web"
    web.rename(shared)
    web.symlink_to(shared, target_is_directory=True)
    root = setup.REPO_ROOT / ".env"
    before = root.read_text()
    with pytest.raises(setup.SetupError, match="symlink"):
        setup.configure(args())
    assert root.read_text() == before
    assert not (shared / ".env.local").exists()


@pytest.mark.parametrize("source", [".env", "web/.env.local", "export"])
@pytest.mark.parametrize("value", ["stale-audience", ""])
@pytest.mark.parametrize("check", [False, True])
def test_audience_must_be_unset_without_modifying_config(
    setup, monkeypatch, source, value, check
):
    """Both commands reject file and shell audiences before claiming valid auth."""
    setup.configure(args())
    name = "GE_IDENTITY__OIDC_AUDIENCE"
    if source == "export":
        monkeypatch.setenv(name, value)
    else:
        path = setup.REPO_ROOT / source
        path.write_text(setup.render(path.read_text(), {name: value}))
    paths = [setup.REPO_ROOT / ".env", setup.REPO_ROOT / "web/.env.local"]
    before = [path.read_bytes() for path in paths]
    with pytest.raises(setup.SetupError, match=name):
        setup.configure(args(check=check))
    assert [path.read_bytes() for path in paths] == before


def test_cookie_lifetime_is_explicit_and_preserves_shorter_valid_value(setup):
    """Fresh auth uses eight hours and an existing shorter lifetime stays intact."""
    setup.configure(args())
    path = setup.REPO_ROOT / "web/.env.local"
    _, web = setup.read_env(path)
    assert web["WORKOS_COOKIE_MAX_AGE"] == "28800"
    path.write_text(setup.render(path.read_text(), {"WORKOS_COOKIE_MAX_AGE": "3600"}))
    setup.configure(args())
    assert setup.read_env(path)[1]["WORKOS_COOKIE_MAX_AGE"] == "3600"
    setup.configure(args(check=True))


@pytest.mark.parametrize("value", ["0", "-1", "28801", "eight-hours", ""])
@pytest.mark.parametrize("check", [False, True])
def test_invalid_cookie_lifetime_refuses_without_writing(setup, value, check):
    """Both commands reject lifetime values outside the reviewed local bound."""
    setup.configure(args())
    path = setup.REPO_ROOT / "web/.env.local"
    path.write_text(setup.render(path.read_text(), {"WORKOS_COOKIE_MAX_AGE": value}))
    paths = [setup.REPO_ROOT / ".env", path]
    before = [p.read_bytes() for p in paths]
    with pytest.raises(setup.SetupError, match="WORKOS_COOKIE_MAX_AGE"):
        setup.configure(args(check=check))
    assert [p.read_bytes() for p in paths] == before


def test_check_refuses_missing_cookie_lifetime(setup):
    """Verification never treats an AuthKit dependency default as reviewed."""
    setup.configure(args())
    path = setup.REPO_ROOT / "web/.env.local"
    path.write_text(
        "\n".join(
            line
            for line in path.read_text().splitlines()
            if not line.startswith("WORKOS_COOKIE_MAX_AGE=")
        )
        + "\n"
    )
    with pytest.raises(setup.SetupError, match="WORKOS_COOKIE_MAX_AGE"):
        setup.configure(args(check=True))


@pytest.mark.parametrize("check", [False, True])
def test_cookie_lifetime_export_override_is_refused(setup, monkeypatch, check):
    """An exported duration cannot override the reviewed env-file duration."""
    setup.configure(args())
    monkeypatch.setenv("WORKOS_COOKIE_MAX_AGE", "86400")
    with pytest.raises(setup.SetupError, match="WORKOS_COOKIE_MAX_AGE"):
        setup.configure(args(check=check))


@pytest.mark.parametrize("check", [False, True])
def test_shared_api_and_web_origin_refuses_without_writing(setup, check):
    """Two documented local servers cannot bind one canonical origin."""
    setup.configure(args())
    paths = [setup.REPO_ROOT / ".env", setup.REPO_ROOT / "web/.env.local"]
    if check:
        paths[1].write_text(
            setup.render(
                paths[1].read_text(), {"GE_API_INTERNAL_URL": "http://LOCALHOST:3000/"}
            )
        )
    before = [p.read_bytes() for p in paths]
    with pytest.raises(setup.SetupError, match="distinct"):
        setup.configure(args(check=check, api_origin="http://LOCALHOST:3000/"))
    assert [p.read_bytes() for p in paths] == before


def test_public_default_never_prompts_for_or_writes_an_admin_key(setup, monkeypatch):
    """Contributor setup uses a public client without administrative authority."""

    def refuse_prompt(*_):
        """Catch any unexpected attempt to request an administrative credential."""
        pytest.fail("Public client setup must not request a WorkOS API key")

    monkeypatch.setattr(setup.getpass, "getpass", refuse_prompt)
    setup.configure(args())
    assert setup.read_env(setup.REPO_ROOT / "web/.env.local")[1]["WORKOS_API_KEY"] == ""
    setup.configure(args(check=True))


@pytest.mark.parametrize("source", [".env", "web/.env.local", "export"])
@pytest.mark.parametrize("check", [False, True])
def test_public_client_refuses_ambient_admin_keys(setup, monkeypatch, source, check):
    """Public setup cannot silently become confidential through an existing key."""
    setup.configure(args())
    if source == "export":
        monkeypatch.setenv("WORKOS_API_KEY", KEY)
    else:
        path = setup.REPO_ROOT / source
        path.write_text(setup.render(path.read_text(), {"WORKOS_API_KEY": KEY}))
    paths = [setup.REPO_ROOT / ".env", setup.REPO_ROOT / "web/.env.local"]
    before = [p.read_bytes() for p in paths]
    with pytest.raises(setup.SetupError, match="public client"):
        setup.configure(args(check=check))
    assert [p.read_bytes() for p in paths] == before


@pytest.mark.parametrize("source", [".env", "web/.env.local", "export"])
@pytest.mark.parametrize("name", ["workos_api_key", "Workos_API_Key"])
@pytest.mark.parametrize("check", [False, True])
def test_public_client_refuses_case_variant_admin_keys(
    setup, monkeypatch, source, name, check
):
    """Python's case-insensitive administrative alias cannot bypass public setup."""
    from ge_api.settings import ApiSettings

    setup.configure(args())
    if source == "export":
        monkeypatch.setenv(name, KEY)
    else:
        path = setup.REPO_ROOT / source
        path.write_text(setup.render(path.read_text(), {name: KEY}))
    root = setup.REPO_ROOT / ".env"
    if source in {".env", "export"}:
        settings = ApiSettings(_env_file=root)  # type: ignore[call-arg]
        assert settings.workos_api_key is not None
        assert settings.workos_api_key.get_secret_value() == KEY
    paths = [root, setup.REPO_ROOT / "web/.env.local"]
    before = [p.read_bytes() for p in paths]
    with pytest.raises(setup.SetupError, match="case-variant|uppercase"):
        setup.configure(args(check=check))
    assert [p.read_bytes() for p in paths] == before


@pytest.mark.parametrize("check", [False, True])
@pytest.mark.parametrize(
    "value",
    [
        "${AN_UNSET_VARIABLE_WITH_A_LONG_NAME}",
        "$AN_UNSET_VARIABLE_WITH_A_LONG_NAME",
        r"\$AN_UNSET_VARIABLE_WITH_A_LONG_NAME",
        "a" * 32 + "'",
        "a" * 32 + "\\",
        "a" * 32 + "\n",
        "a" * 32 + '"',
    ],
)
def test_cookie_secret_interpolation_is_refused_before_writing(setup, value, check):
    """A literal-length check cannot approve bytes Next's dotenv loader expands."""
    setup.configure(args())
    path = setup.REPO_ROOT / "web/.env.local"
    path.write_text(setup.render(path.read_text(), {"WORKOS_COOKIE_PASSWORD": value}))
    assert len(setup.read_env(path)[1]["WORKOS_COOKIE_PASSWORD"]) >= 32
    paths = [setup.REPO_ROOT / ".env", path]
    before = [p.read_bytes() for p in paths]
    with pytest.raises(setup.SetupError, match="literal"):
        setup.configure(args(check=check))
    assert [p.read_bytes() for p in paths] == before


@pytest.mark.parametrize(
    "value",
    [
        "synthetic_URL-safe-cookie-secret-with-32-characters",
        "synthetic/base64+cookie/password/with+32+characters=",
    ],
)
def test_supported_cookie_password_is_preserved_as_literal_bytes(setup, value):
    """Base64 and URL-safe passwords retain the same bytes when setup repeats."""
    path = setup.REPO_ROOT / "web/.env.local"
    path.write_text(setup.assignment("WORKOS_COOKIE_PASSWORD", value))
    setup.configure(args())
    assert setup.read_env(path)[1]["WORKOS_COOKIE_PASSWORD"] == value
    setup.configure(args(check=True))


@pytest.mark.parametrize("source", ["web/.env.local", "export"])
@pytest.mark.parametrize(
    "name",
    [
        "Workos_COOKIE_PASSWORD",
        "workos_client_id",
        "next_public_Workos_redirect_uri",
        "ge_environment_name",
        "ge_api_database_url",
        "GE_Api_DATABASE_URL",
        "Ge_API_CLOUD_SQL_INSTANCE",
    ],
)
@pytest.mark.parametrize("check", [False, True])
def test_managed_setting_names_are_canonical_in_every_source(
    setup, monkeypatch, source, name, check
):
    """Case-variant managed names cannot create different Python and Next views."""
    setup.configure(args())
    if source == "export":
        monkeypatch.setenv(name, "synthetic-value")
    else:
        path = setup.REPO_ROOT / source
        path.write_text(setup.render(path.read_text(), {name: "synthetic-value"}))
    with pytest.raises(setup.SetupError, match="case-variant"):
        setup.configure(args(check=check))


def test_key_file_requires_owner_opt_in(setup):
    """Passing a key file cannot change contributor setup into administrative mode."""
    with pytest.raises(setup.SetupError, match="owner-api-key"):
        setup.configure(args(key_file=setup.REPO_ROOT / "private-key"))


def test_owner_mode_does_not_reuse_existing_key_silently(setup, monkeypatch):
    """An owner must explicitly supply the key for a new administrative setup."""
    path = setup.REPO_ROOT / "web/.env.local"
    path.write_text(setup.assignment("WORKOS_API_KEY", KEY))
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: False)
    with pytest.raises(setup.SetupError, match="key-file"):
        setup.configure(args(owner_api_key=True))
    monkeypatch.setenv("WORKOS_API_KEY", KEY)
    setup.configure(args(owner_api_key=True))
    setup.configure(args(owner_api_key=True, check=True))


@pytest.mark.parametrize("check", [False, True])
@pytest.mark.parametrize("backend_key", ["sk_live_synthetic_key", "sk_test_other_key"])
def test_owner_mode_refuses_a_different_active_backend_key(setup, check, backend_key):
    """Local staging owner auth cannot use another environment for API invitations."""
    from ge_api.settings import ApiSettings

    key_path = setup.REPO_ROOT / "owner-key"
    key_path.write_text(KEY)
    key_path.chmod(0o600)
    setup.configure(args(owner_api_key=True, key_file=key_path))
    root = setup.REPO_ROOT / ".env"
    root.write_text(setup.render(root.read_text(), {"WORKOS_API_KEY": backend_key}))
    settings = ApiSettings(_env_file=root)  # type: ignore[call-arg]
    assert settings.workos_api_key is not None
    assert settings.workos_api_key.get_secret_value() == backend_key
    paths = [root, setup.REPO_ROOT / "web/.env.local"]
    before = [p.read_bytes() for p in paths]
    with pytest.raises(setup.SetupError, match="Backend WorkOS key"):
        setup.configure(args(owner_api_key=True, key_file=key_path, check=check))
    assert [p.read_bytes() for p in paths] == before


def test_owner_mode_preserves_a_matching_backend_key(setup):
    """An existing owner backend key can match the supplied staging key."""
    key_path = setup.REPO_ROOT / "owner-key"
    key_path.write_text(KEY)
    key_path.chmod(0o600)
    root = setup.REPO_ROOT / ".env"
    root.write_text(setup.render(root.read_text(), {"WORKOS_API_KEY": KEY}))
    setup.configure(args(owner_api_key=True, key_file=key_path))
    setup.configure(args(owner_api_key=True, check=True))
    assert setup.read_env(root)[1]["WORKOS_API_KEY"] == KEY


@pytest.mark.parametrize("check", [False, True])
@pytest.mark.parametrize("file", [".env.development.local", ".env.development", ".env"])
@pytest.mark.parametrize(
    "setting",
    ["WORKOS_API_KEY", "WORKOS_CLIENT_ID", "GE_IDENTITY__BACKEND", "GE_WEB_ORIGIN"],
)
def test_alternate_next_dev_sources_are_refused(setup, file, setting, check):
    """Setup cannot certify one web file while Next also loads another env source."""
    setup.configure(args())
    alternate = setup.REPO_ROOT / "web" / file
    alternate.write_text(setup.assignment(setting, "stale-synthetic-value"))
    paths = [setup.REPO_ROOT / ".env", setup.REPO_ROOT / "web/.env.local", alternate]
    before = [p.read_bytes() for p in paths]
    with pytest.raises(setup.SetupError, match="alternate Next"):
        setup.configure(args(check=check))
    assert [p.read_bytes() for p in paths] == before


@pytest.mark.parametrize("check", [False, True])
@pytest.mark.parametrize("value", ["${AN_UNSET_VARIABLE}", "${AN_UNSET_VARIABLE:-}"])
def test_interpolated_required_database_url_is_refused(
    setup, monkeypatch, value, check
):
    """A raw placeholder cannot stand in for the URL ApiSettings needs at startup."""
    from ge_api.settings import ApiSettings

    setup.configure(args())
    monkeypatch.delenv("AN_UNSET_VARIABLE", raising=False)
    root = setup.REPO_ROOT / ".env"
    root.write_text(setup.render(root.read_text(), {"GE_API_DATABASE_URL": value}))
    settings = ApiSettings(_env_file=root)  # type: ignore[call-arg]
    assert settings.database_url == ""
    paths = [root, setup.REPO_ROOT / "web/.env.local"]
    before = [p.read_bytes() for p in paths]
    with pytest.raises(setup.SetupError, match="literal GE_API_DATABASE_URL"):
        setup.configure(args(check=check))
    assert [p.read_bytes() for p in paths] == before


@pytest.mark.parametrize("api", ["http://127.0.0.1:3000", "http://localhost:3000"])
@pytest.mark.parametrize("check", [False, True])
def test_loopback_aliases_require_distinct_server_ports(setup, api, check):
    """Supported Next and API commands bind IPv4 regardless of URL host aliases."""
    setup.configure(args())
    if check:
        path = setup.REPO_ROOT / "web/.env.local"
        path.write_text(setup.render(path.read_text(), {"GE_API_INTERNAL_URL": api}))
    with pytest.raises(setup.SetupError, match="distinct"):
        setup.configure(args(check=check, api_origin=api))


@pytest.mark.parametrize("target", ["web", "api"])
@pytest.mark.parametrize("check", [False, True])
def test_ipv6_origins_refused_for_ipv4_launch_commands(setup, target, check):
    """An IPv6 origin cannot claim consistency with the documented IPv4 binds."""
    setup.configure(args())
    value = "http://[::1]:" + ("3000" if target == "web" else "8001")
    updates = {"web_origin" if target == "web" else "api_origin": value}
    if check:
        path = setup.REPO_ROOT / "web/.env.local"
        key = "GE_WEB_ORIGIN" if target == "web" else "GE_API_INTERNAL_URL"
        path.write_text(setup.render(path.read_text(), {key: value}))
    with pytest.raises(setup.SetupError, match="loopback"):
        setup.configure(args(check=check, **updates))


@pytest.mark.parametrize("check", [False, True])
def test_root_case_variant_duplicates_refused_before_runtime_override(setup, check):
    """Pydantic's case-insensitive env parsing cannot override the helper's view."""
    setup.configure(args())
    path = setup.REPO_ROOT / ".env"
    with path.open("a") as handle:
        handle.write("ge_identity__backend=dev_header\n")
    before = path.read_bytes()
    with pytest.raises(setup.SetupError, match="Duplicate"):
        setup.configure(args(check=check))
    assert path.read_bytes() == before


@pytest.mark.parametrize("check", [False, True])
def test_root_noncanonical_ge_alias_refused_before_render(setup, check):
    """A single lowercase spelling must not survive beside generated GE settings."""
    setup.configure(args())
    path = setup.REPO_ROOT / ".env"
    path.write_text(
        path.read_text().replace("GE_IDENTITY__BACKEND", "ge_identity__backend")
    )
    with pytest.raises(setup.SetupError, match="uppercase"):
        setup.configure(args(check=check))


@pytest.mark.parametrize("source", [".env", "web/.env.local", "export"])
@pytest.mark.parametrize("name", ["GE_IDENTITY", "ge_identity"])
@pytest.mark.parametrize("check", [False, True])
def test_aggregate_identity_refused_in_every_source(
    setup, monkeypatch, source, name, check
):
    """Aggregate JSON must not inject identity settings beyond the leaf contract."""
    setup.configure(args())
    value = '{"backend":"dev_header","oidc_audience":"stale"}'
    if source == "export":
        monkeypatch.setenv(name, value)
    else:
        path = setup.REPO_ROOT / source
        path.write_text(setup.render(path.read_text(), {name: value}))
    with pytest.raises(setup.SetupError, match="GE_IDENTITY|uppercase"):
        setup.configure(args(check=check))


@pytest.mark.parametrize("name", ["ge_identity__backend", "Ge_Identity__oidc_audience"])
@pytest.mark.parametrize("check", [False, True])
def test_case_variant_identity_exports_refused(setup, monkeypatch, name, check):
    """Shell aliases cannot bypass consistency checks against generated leaf names."""
    setup.configure(args())
    monkeypatch.setenv(name, "stale-synthetic-value")
    with pytest.raises(setup.SetupError, match="case-variant"):
        setup.configure(args(check=check))


def test_default_api_uses_documented_ipv4_bind(setup, monkeypatch):
    """CLI defaults produce an explicit IPv4 upstream for Node's server fetch."""
    monkeypatch.setattr(setup.sys, "argv", [str(SCRIPT), "--client-id", CLIENT])
    assert setup.main() == 0
    assert (
        setup.read_env(setup.REPO_ROOT / "web/.env.local")[1]["GE_API_INTERNAL_URL"]
        == "http://127.0.0.1:8001"
    )


def test_custom_localhost_api_is_pinned_to_ipv4_upstream(setup):
    """A localhost flag cannot leave the server bridge dependent on DNS family order."""
    setup.configure(args(api_origin="http://LOCALHOST:8117/"))
    assert (
        setup.read_env(setup.REPO_ROOT / "web/.env.local")[1]["GE_API_INTERNAL_URL"]
        == "http://127.0.0.1:8117"
    )


def test_foundation_onboarding_matches_public_helper_contract():
    """The linked foundation cannot send contributors to another issuer or admin key."""
    path = SCRIPT.parents[1] / "okf/runbooks/workos-auth-foundation.md"
    rows = {
        parts[1].strip().strip("`"): parts[2].strip()
        for line in path.read_text().splitlines()
        if line.lstrip().startswith("| `")
        for parts in [line.split("|")]
    }
    assert (
        "https://api.workos.com/user_management/<client-id>"
        in rows["GE_IDENTITY__OIDC_ISSUER"]
    )
    assert "public PKCE" in rows["WORKOS_API_KEY"]
    assert "owner-only" in rows["WORKOS_API_KEY"]
    assert "28800" in rows["WORKOS_COOKIE_MAX_AGE"]


def test_check_refuses_api_hostname_alias(setup):
    """Read-only validation requires an upstream matching the IPv4 API bind."""
    setup.configure(args())
    path = setup.REPO_ROOT / "web/.env.local"
    path.write_text(
        setup.render(path.read_text(), {"GE_API_INTERNAL_URL": "http://localhost:8001"})
    )
    with pytest.raises(setup.SetupError, match="IPv4"):
        setup.configure(args(check=True))


@pytest.mark.parametrize("name", ["ge_api_database_url", "GE_Api_DATABASE_URL"])
@pytest.mark.parametrize("value", ["", "postgresql+asyncpg://other@/other"])
@pytest.mark.parametrize("check", [False, True])
def test_database_alias_export_is_refused_before_runtime_override(
    setup, monkeypatch, name, value, check
):
    """ApiSettings accepts a case-variant export ahead of the root database URL."""
    from ge_api.settings import ApiSettings

    setup.configure(args())
    paths = [setup.REPO_ROOT / ".env", setup.REPO_ROOT / "web/.env.local"]
    original = {path: (path.read_bytes(), path.stat().st_mode) for path in paths}
    monkeypatch.setenv(name, value)
    runtime = ApiSettings(_env_file=paths[0])  # type: ignore[call-arg]
    assert runtime.database_url == value
    with pytest.raises(setup.SetupError, match="case-variant"):
        setup.configure(args(check=check))
    assert original == {
        path: (path.read_bytes(), path.stat().st_mode) for path in paths
    }


def test_foundation_records_bounded_real_provider_acceptance():
    """Owner acceptance is recorded without certifying another invited developer."""
    body = (SCRIPT.parents[1] / "okf/runbooks/workos-auth-foundation.md").read_text()
    scope = body.split("## Scope and current evidence", 1)[1].split("##", 1)[0]
    assert "have not yet been supplied/verified" not in scope
    assert "staging/local worktree" in scope
    assert "Each collaborator" in scope
    assert "their own invited identity and provider credentials" in scope
