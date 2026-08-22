"""R0: one visible-task URL cannot cross a principal boundary in a shared cache."""

from __future__ import annotations

import httpx
import psycopg
from p1_109_harness import (
    BENCHMARK_TASK_ID,
    CONTRIBUTOR,
    CONTRIBUTOR_TASK_ID,
    DATABASE_NAME,
    DEFAULT_DSN,
    READ_ONLY,
    running_harness,
    validated_database_url,
)
from psycopg import sql


def _task_page(client: httpx.Client, url: str, principal: str) -> tuple[dict, dict]:
    response = client.get(url, headers={"X-Dev-User": principal})
    response.raise_for_status()
    return response.json(), dict(response.headers)


def _ids(page: dict) -> list[str]:
    return sorted(item["task_id"] for item in page["items"])


def _audit_private_headers(
    label: str,
    headers: dict,
    violations: list[str],
) -> None:
    cache_control = headers.get("cache-control", "").casefold()
    vary = {
        item.strip().casefold()
        for item in headers.get("vary", "").split(",")
        if item.strip()
    }
    if "private" not in cache_control or "no-store" not in cache_control:
        violations.append(f"{label} lacks Cache-Control: private, no-store")
    if "x-dev-user" not in vary:
        violations.append(f"{label} lacks Vary: X-Dev-User")


def _drop_isolated_database(database_url: str) -> None:
    url = validated_database_url(database_url)
    admin_url = url.set(drivername="postgresql", database="postgres").render_as_string(
        hide_password=False
    )
    with psycopg.connect(admin_url, autocommit=True) as connection:
        connection.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (DATABASE_NAME,),
        )
        connection.execute(
            sql.SQL("DROP DATABASE {}").format(sql.Identifier(DATABASE_NAME))
        )


def test_same_visible_task_url_isolated_by_principal_through_shared_cache() -> None:
    database_url = DEFAULT_DSN
    with running_harness(database_url) as harness, httpx.Client(timeout=10) as client:
        path = "/tasks?offset=0&limit=50"
        exact_proxy_url = harness.proxy_url + path

        contributor_direct, contributor_direct_headers = _task_page(
            client, harness.api_url + path, CONTRIBUTOR
        )
        read_only_direct, read_only_direct_headers = _task_page(
            client, harness.api_url + path, READ_ONLY
        )
        assert contributor_direct["total"] == 2
        assert _ids(contributor_direct) == sorted(
            [BENCHMARK_TASK_ID, CONTRIBUTOR_TASK_ID]
        )
        assert read_only_direct["total"] == 1
        assert _ids(read_only_direct) == [BENCHMARK_TASK_ID]

        contributor_cached, contributor_headers = _task_page(
            client, exact_proxy_url, CONTRIBUTOR
        )
        read_only_cached, read_only_headers = _task_page(
            client, exact_proxy_url, READ_ONLY
        )
        contributor_repeated, contributor_repeated_headers = _task_page(
            client, exact_proxy_url, CONTRIBUTOR
        )

        violations: list[str] = []
        for label, headers in (
            ("direct contributor GET /tasks", contributor_direct_headers),
            ("direct read-only GET /tasks", read_only_direct_headers),
            ("proxied contributor GET /tasks", contributor_headers),
            ("proxied read-only GET /tasks", read_only_headers),
            ("repeated contributor GET /tasks", contributor_repeated_headers),
        ):
            _audit_private_headers(label, headers, violations)
        if contributor_cached != contributor_direct:
            violations.append("contributor proxy rows/total differ from its authority")
        if read_only_cached != read_only_direct:
            violations.append("read-only proxy rows/total replay another principal")
        if contributor_repeated != contributor_direct:
            violations.append(
                "repeated contributor rows/total differ from its authority"
            )
        if contributor_headers.get("x-p1-109-cache") != "MISS":
            violations.append("contributor request did not enter the real proxy")
        if read_only_headers.get("x-p1-109-cache") != "MISS":
            violations.append("read-only request reused a shared cached response")
        if contributor_repeated_headers.get("x-p1-109-cache") != "MISS":
            violations.append("repeated contributor request reused a cached response")
        for label, headers in (
            ("contributor", contributor_headers),
            ("read-only", read_only_headers),
            ("repeated contributor", contributor_repeated_headers),
        ):
            if headers.get("x-p1-109-stored-entries") != "0":
                violations.append(f"shared cache stored a {label} representation")

        assert not violations, "; ".join(violations)


def test_single_private_task_read_isolated_by_principal_through_shared_cache() -> None:
    with running_harness(DEFAULT_DSN) as harness, httpx.Client(timeout=10) as client:
        path = f"/tasks/{CONTRIBUTOR_TASK_ID}"
        direct_contributor = client.get(
            harness.api_url + path, headers={"X-Dev-User": CONTRIBUTOR}
        )
        direct_read_only = client.get(
            harness.api_url + path, headers={"X-Dev-User": READ_ONLY}
        )
        proxied_contributor = client.get(
            harness.proxy_url + path, headers={"X-Dev-User": CONTRIBUTOR}
        )
        proxied_read_only = client.get(
            harness.proxy_url + path, headers={"X-Dev-User": READ_ONLY}
        )

        assert direct_contributor.status_code == 200
        assert direct_read_only.status_code == 404
        violations: list[str] = []
        for label, response in (
            ("direct contributor GET /tasks/{id}", direct_contributor),
            ("direct read-only GET /tasks/{id}", direct_read_only),
            ("proxied contributor GET /tasks/{id}", proxied_contributor),
            ("proxied read-only GET /tasks/{id}", proxied_read_only),
        ):
            _audit_private_headers(label, dict(response.headers), violations)
        if proxied_contributor.status_code != 200:
            violations.append("contributor private task was not visible through proxy")
        if proxied_read_only.status_code != 404:
            violations.append("private task representation crossed principal boundary")
        for label, response in (
            ("contributor", proxied_contributor),
            ("read-only", proxied_read_only),
        ):
            if response.headers.get("x-p1-109-cache") != "MISS":
                violations.append(f"{label} single-task request reused shared cache")
            if response.headers.get("x-p1-109-stored-entries") != "0":
                violations.append(f"shared cache stored {label} single-task response")

        assert not violations, "; ".join(violations)


def test_private_task_boundary_survives_handled_and_unhandled_failures() -> None:
    database_url = DEFAULT_DSN
    with running_harness(database_url) as harness, httpx.Client(timeout=10) as client:
        handled_path = "/tasks?offset=-1&limit=50"
        handled_responses = (
            (
                "direct contributor handled failure",
                client.get(
                    harness.api_url + handled_path,
                    headers={"X-Dev-User": CONTRIBUTOR},
                ),
            ),
            (
                "direct read-only handled failure",
                client.get(
                    harness.api_url + handled_path,
                    headers={"X-Dev-User": READ_ONLY},
                ),
            ),
            (
                "proxied contributor handled failure",
                client.get(
                    harness.proxy_url + handled_path,
                    headers={"X-Dev-User": CONTRIBUTOR},
                ),
            ),
            (
                "proxied read-only handled failure",
                client.get(
                    harness.proxy_url + handled_path,
                    headers={"X-Dev-User": READ_ONLY},
                ),
            ),
        )
        handled_violations: list[str] = []
        for label, response in handled_responses:
            assert response.status_code == 422
            _audit_private_headers(label, dict(response.headers), handled_violations)
        assert not handled_violations, "; ".join(handled_violations)

        _drop_isolated_database(database_url)
        exact_path = "/tasks?offset=0&limit=50"
        unhandled_responses = (
            (
                "direct contributor unhandled failure",
                client.get(
                    harness.api_url + exact_path,
                    headers={"X-Dev-User": CONTRIBUTOR},
                ),
            ),
            (
                "direct read-only unhandled failure",
                client.get(
                    harness.api_url + exact_path,
                    headers={"X-Dev-User": READ_ONLY},
                ),
            ),
            (
                "proxied contributor unhandled failure",
                client.get(
                    harness.proxy_url + exact_path,
                    headers={"X-Dev-User": CONTRIBUTOR},
                ),
            ),
            (
                "proxied read-only unhandled failure",
                client.get(
                    harness.proxy_url + exact_path,
                    headers={"X-Dev-User": READ_ONLY},
                ),
            ),
        )
        unhandled_violations: list[str] = []
        for label, response in unhandled_responses:
            assert response.status_code == 500
            _audit_private_headers(label, dict(response.headers), unhandled_violations)
        for label, response in unhandled_responses[2:]:
            if response.headers.get("x-p1-109-cache") != "MISS":
                unhandled_violations.append(f"{label} bypassed the real proxy")
            if response.headers.get("x-p1-109-stored-entries") != "0":
                unhandled_violations.append(f"{label} was stored by the shared cache")
        assert not unhandled_violations, "; ".join(unhandled_violations)
