"""AC-P2-04/05: shortcuts are account-scoped, never a source of read permissions."""

from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from api.routes.v1 import knowledge_preferences as prefs


@pytest.mark.asyncio
async def test_preferences_use_authenticated_account(monkeypatch):
    app = FastAPI()
    app.include_router(prefs.router, prefix="/preferences")
    app.dependency_overrides[prefs.get_current_user_id] = lambda: "me"
    db = AsyncMock()
    db.find_one.return_value = None
    db.find_one_and_update.return_value = {"_id": "me", "groups": [{"name": "工程", "ids": ["a", "b"]}]}
    monkeypatch.setattr(prefs, "_collection", AsyncMock(return_value=db))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        initial = await client.get("/preferences")
        assert initial.json()["data"] == {"favorites": [], "recent": [], "groups": []}
        db.find_one.assert_awaited_once_with({"_id": "me"})
        for change in [
            {"action": "favorite", "id": "a", "enabled": True},
            {"action": "recent", "ids": ["a"]},
            {"action": "save", "name": "工程", "ids": ["a", "b"]},
            {"action": "remove", "name": "工程"},
        ]:
            response = await client.patch("/preferences", json={**change, "user_id": "other"})
            assert response.status_code == 200
            assert "_id" not in response.json()["data"]
            assert db.find_one_and_update.await_args.args[0] == {"_id": "me"}
        for change in [
            {"action": "favorite", "id": "", "enabled": True},
            {"action": "save", "name": " ", "ids": ["a", "b"]},
            {"action": "save", "name": "工程", "ids": ["a", "a"]},
            {"action": "save", "name": "工程", "ids": []},
        ]:
            assert (await client.patch("/preferences", json=change)).status_code == 422
        assert db.find_one_and_update.await_count == 4
