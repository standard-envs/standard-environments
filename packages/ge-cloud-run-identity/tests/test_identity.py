from __future__ import annotations

import asyncio
import gc
import threading
import time

import pytest

from ge_cloud_run_identity import CloudRunIdentityTokenProvider


@pytest.mark.asyncio
async def test_identity_token_is_cached_until_refresh_window(monkeypatch) -> None:
    calls = 0

    def fetch(_request, audience: str) -> str:
        nonlocal calls
        calls += 1
        assert audience == "https://management.example"
        return "secret-id-token"

    monkeypatch.setattr("ge_cloud_run_identity.id_token.fetch_id_token", fetch)
    monkeypatch.setattr(
        "ge_cloud_run_identity.google.auth.jwt.decode",
        lambda _token, verify: {"exp": time.time() + 600},
    )
    provider = CloudRunIdentityTokenProvider("https://management.example")

    assert await provider() == "secret-id-token"
    assert await provider() == "secret-id-token"
    assert calls == 1


@pytest.mark.asyncio
async def test_a_token_inside_its_refresh_window_is_fetched_again(monkeypatch) -> None:
    """A token within 60 s of its expiry is not served; each call fetches a new one."""
    tokens = iter(["first-id-token", "second-id-token"])
    monkeypatch.setattr(
        "ge_cloud_run_identity.id_token.fetch_id_token",
        lambda _request, _audience: next(tokens),
    )
    monkeypatch.setattr(
        "ge_cloud_run_identity.google.auth.jwt.decode",
        lambda _token, verify: {"exp": time.time() + 30},
    )
    provider = CloudRunIdentityTokenProvider("https://management.example")

    assert await provider() == "first-id-token"
    assert await provider() == "second-id-token"


@pytest.mark.asyncio
async def test_identity_token_without_expiry_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr(
        "ge_cloud_run_identity.id_token.fetch_id_token",
        lambda _request, _audience: "secret-id-token",
    )
    monkeypatch.setattr(
        "ge_cloud_run_identity.google.auth.jwt.decode",
        lambda _token, verify: {},
    )
    provider = CloudRunIdentityTokenProvider("https://management.example")

    with pytest.raises(RuntimeError, match="no expiry") as caught:
        await provider()

    assert "secret-id-token" not in str(caught.value)


@pytest.mark.asyncio
async def test_a_credentials_file_mints_the_token_without_ambient_adc(
    monkeypatch, tmp_path
) -> None:
    """The worker keeps user ADC for storage; the gateway token comes from the
    impersonated file named in settings, never from GOOGLE_APPLICATION_CREDENTIALS."""
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setattr(
        "ge_cloud_run_identity.id_token.fetch_id_token",
        lambda _request, _audience: pytest.fail("ambient ADC must not be consulted"),
    )
    path = tmp_path / "impersonated.json"
    path.write_text("{}")

    class Source:
        pass

    class IdCreds:
        def __init__(self, source, target_audience, include_email):
            assert isinstance(source, Source)
            assert target_audience == "https://management.example" and include_email
            self.token = None

        def refresh(self, _request):
            self.token = "file-id-token"

    monkeypatch.setattr(
        "ge_cloud_run_identity.google.auth.load_credentials_from_file",
        lambda file, scopes: (Source(), "project") if file == str(path) else None,
    )
    monkeypatch.setattr(
        "ge_cloud_run_identity.impersonated_credentials.IDTokenCredentials", IdCreds
    )
    monkeypatch.setattr(
        "ge_cloud_run_identity.google.auth.jwt.decode",
        lambda _token, verify: {"exp": time.time() + 600},
    )
    provider = CloudRunIdentityTokenProvider(
        "https://management.example", credentials_file=str(path)
    )

    assert await provider() == "file-id-token"


@pytest.mark.asyncio
async def test_callers_after_a_timed_out_wait_share_the_fetch_still_running(
    monkeypatch,
) -> None:
    """A cancelled wait leaves its fetch thread running, so later callers wait on that
    fetch instead of starting a second one beside it."""
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def fetch(_request, _audience: str) -> str:
        """Count the fetch, then stall until the test releases it."""
        nonlocal calls
        calls += 1
        started.set()
        release.wait()
        return "secret-id-token"

    monkeypatch.setattr("ge_cloud_run_identity.id_token.fetch_id_token", fetch)
    monkeypatch.setattr(
        "ge_cloud_run_identity.google.auth.jwt.decode",
        lambda _token, verify: {"exp": time.time() + 600},
    )
    provider = CloudRunIdentityTokenProvider("https://management.example")
    try:
        timed_out = asyncio.create_task(provider())
        assert await asyncio.to_thread(started.wait, 5)
        timed_out.cancel()
        with pytest.raises(asyncio.CancelledError):
            await timed_out
        later = [asyncio.create_task(provider()) for _ in range(2)]
        # Review finding shown invalid: asyncio runs ready tasks in order, so one yield
        # runs both callers to their wait while the fetch blocks on `release`, and no
        # token is cached yet; a caller that starts its own fetch fails `calls == 1`.
        await asyncio.sleep(0)
    finally:
        release.set()

    assert await asyncio.gather(*later) == ["secret-id-token"] * 2
    assert calls == 1


@pytest.mark.asyncio
async def test_a_failed_fetch_is_not_shared_with_the_next_caller(monkeypatch) -> None:
    """A failed fetch raises to its waiters, and the next caller starts a new fetch."""
    outcomes: list[str | Exception] = [
        RuntimeError("metadata server unavailable"),
        "secret-id-token",
    ]

    def fetch(_request, _audience: str) -> str:
        """Fail once, then return the token."""
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr("ge_cloud_run_identity.id_token.fetch_id_token", fetch)
    monkeypatch.setattr(
        "ge_cloud_run_identity.google.auth.jwt.decode",
        lambda _token, verify: {"exp": time.time() + 600},
    )
    provider = CloudRunIdentityTokenProvider("https://management.example")

    with pytest.raises(RuntimeError, match="metadata server unavailable"):
        await provider()
    assert await provider() == "secret-id-token"


@pytest.mark.asyncio
async def test_a_fetch_that_fails_after_its_callers_left_logs_no_unretrieved_error(
    monkeypatch,
) -> None:
    """Once every caller stops waiting, a failed fetch still has its failure retrieved,
    so asyncio logs no "Task exception was never retrieved" when the task is freed."""
    started = threading.Event()
    release = threading.Event()

    def fetch(_request, _audience: str) -> str:
        """Stall until the test releases the fetch, then fail."""
        started.set()
        release.wait()
        raise RuntimeError("metadata server unavailable")

    monkeypatch.setattr("ge_cloud_run_identity.id_token.fetch_id_token", fetch)
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    logged: list[str] = []
    loop.set_exception_handler(lambda _loop, context: logged.append(context["message"]))
    provider = CloudRunIdentityTokenProvider("https://management.example")
    try:
        caller = asyncio.create_task(provider())
        assert await asyncio.to_thread(started.wait, 5)
        fetching = provider._fetching
        assert fetching is not None
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        release.set()
        await asyncio.wait({fetching})
        del fetching
        gc.collect()
    finally:
        release.set()
        loop.set_exception_handler(previous)

    assert logged == []
