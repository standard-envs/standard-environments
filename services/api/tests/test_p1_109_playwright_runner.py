"""Focused contracts for the isolated Playwright live-gate launcher."""

from __future__ import annotations

from pathlib import Path

from p1_109_playwright import build_invocation


def test_launcher_builds_unique_coherent_invocations(tmp_path: Path) -> None:
    ports = iter((41001, 41002, 41003, 42001, 42002, 42003))
    tokens = iter(("a1b2c3d4e5f6", "0f1e2d3c4b5a"))
    environment = {
        "GE_API_TEST_DATABASE_URL": (
            "postgresql+asyncpg://ge:ge@127.0.0.1:5432/ge_test_p1_109_b1a"
        )
    }

    first = build_invocation(
        environment,
        receipt_root=tmp_path,
        free_port=lambda: next(ports),
        token_hex=lambda _size: next(tokens),
    )
    second = build_invocation(
        environment,
        receipt_root=tmp_path,
        free_port=lambda: next(ports),
        token_hex=lambda _size: next(tokens),
    )

    assert first.database_url.endswith("/ge_test_p1_109_b1a_pw_a1b2c3d4e5f6")
    assert second.database_url.endswith("/ge_test_p1_109_b1a_pw_0f1e2d3c4b5a")
    assert first.receipt != second.receipt
    assert first.receipt.parent == tmp_path
    assert first.playwright_environment() == {
        "GE_P1_109_MANAGED_SERVER": "1",
        "GE_P1_109_API_URL": "http://127.0.0.1:41001",
        "GE_P1_109_PROXY_URL": "http://127.0.0.1:41002",
        "GE_P1_109_NEXT_URL": "http://127.0.0.1:41003",
        "GE_P1_109_DATABASE_URL": first.database_url,
        "GE_P1_109_DATABASE_SUFFIX": "_pw_a1b2c3d4e5f6",
        "GE_P1_109_API_PORT": "41001",
        "GE_P1_109_PROXY_PORT": "41002",
        "GE_P1_109_NEXT_PORT": "41003",
        "GE_P1_109_RECEIPT": str(first.receipt),
        "GE_P1_109_CONTRIBUTOR_ID": "dev-contributor",
        "GE_P1_109_READ_ONLY_ID": "dev-lab",
    }


def test_launcher_honors_valid_caller_ports_and_rejects_duplicates(
    tmp_path: Path,
) -> None:
    environment = {
        "GE_API_TEST_DATABASE_URL": (
            "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_p1_109_b1a"
        ),
        "GE_P1_109_API_PORT": "51001",
        "GE_P1_109_PROXY_PORT": "51002",
        "GE_P1_109_NEXT_PORT": "51003",
    }
    invocation = build_invocation(
        environment,
        receipt_root=tmp_path,
        token_hex=lambda _size: "123456789abc",
    )

    assert (invocation.api_port, invocation.proxy_port, invocation.next_port) == (
        51001,
        51002,
        51003,
    )

    environment["GE_P1_109_NEXT_PORT"] = "51001"
    try:
        build_invocation(
            environment,
            receipt_root=tmp_path,
            token_hex=lambda _size: "123456789abc",
        )
    except ValueError as error:
        assert str(error) == "live Playwright ports must be distinct"
    else:
        raise AssertionError("duplicate caller-provided ports were accepted")
