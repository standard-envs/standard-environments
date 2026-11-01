"""Explicit authorized demand for personal model pages in affected flow tests."""

import httpx
from fastapi import FastAPI, HTTPException, Request

from ge_api.deps import get_current_user
from ge_api.routers import leaderboard_model_groups
from ge_api.services.identity import DatabasePrincipalRepository


def model_group_app(factory):
    """Use the production routes and committed identity with real request commits."""
    app = FastAPI()
    app.include_router(leaderboard_model_groups.router)
    app.state.sessionmaker = factory
    identity = DatabasePrincipalRepository(factory)

    async def current_user(request: Request):
        """Resolve the current role and activity on each authenticated request."""
        principal = await identity.principal_for(request.headers["X-Dev-User"])
        if principal is None:
            raise HTTPException(401, "inactive account")
        return principal

    app.dependency_overrides[get_current_user] = current_user
    return app


async def prepare_personal_model_pages(factory, dataset, creators):
    """Prepare only the named creators' own pages through admitted REST requests."""
    transport = httpx.ASGITransport(
        app=model_group_app(factory), raise_app_exceptions=False
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for creator in creators:
            response = await client.get(
                f"/datasets/{dataset}/leaderboard/model-groups",
                params={"kind": "custom"},
                headers={"X-Dev-User": creator},
            )
            assert response.status_code == 200, response.text
