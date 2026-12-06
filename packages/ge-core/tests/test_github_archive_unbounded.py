"""GitHub harness archives are not refused at the former compressed limit."""

import httpx

from ge_core.github_app import GithubApp, GithubAppConfig


async def test_github_archive_downloads_past_the_old_limit():
    """A 33 MiB GitHub archive is returned intact through the real client method."""
    payload = b"x" * (33 * 1024 * 1024)

    def respond(_request):
        """Serve archive bytes without a network connection."""
        return httpx.Response(200, content=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        github = GithubApp(GithubAppConfig(1, "test", "key", "id", "secret"), client)
        archive = b"".join(
            [chunk async for chunk in github.archive("token", "owner/repo", "a" * 40)]
        )
    assert len(archive) == len(payload) and archive == payload
