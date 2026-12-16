"""Per-account homepage shortcuts. IDs are bookmarks, never grants of access."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, StringConstraints, field_validator
from pymongo import ReturnDocument

from api.dependencies.auth import get_current_user_id
from db.mongodb.connection.mongodb_manager import get_mongodb_manager

router = APIRouter(tags=["KnowledgePreferences"])
KbId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class Favorite(BaseModel):
    action: Literal["favorite"]
    id: KbId
    enabled: bool


class Recent(BaseModel):
    action: Literal["recent"]
    ids: list[KbId] = Field(min_length=1, max_length=10)


class SaveGroup(BaseModel):
    action: Literal["save"]
    name: Name
    ids: list[KbId] = Field(min_length=2, max_length=100)

    @field_validator("ids")
    @classmethod
    def unique_libraries(cls, ids: list[str]) -> list[str]:
        if len(set(ids)) != len(ids):
            raise ValueError("组合内不能重复选择同一个知识库")
        return ids


class RemoveGroup(BaseModel):
    action: Literal["remove"]
    name: Name


def change_fields(change: Favorite | Recent | SaveGroup | RemoveGroup) -> dict:
    """Atomic per-field edits keep concurrent tabs from replacing unrelated preferences."""
    if isinstance(change, (Favorite, Recent)):
        key = "recent" if isinstance(change, Recent) else "favorites"
        ids = list(dict.fromkeys(change.ids)) if isinstance(change, Recent) else [change.id]
        add = [] if isinstance(change, Favorite) and not change.enabled else ids
        rest = {"$filter": {"input": {"$ifNull": [f"${key}", []]}, "cond": {"$not": [{"$in": ["$$this", ids]}]}}}
        return {key: {"$slice": [{"$concatArrays": [add, rest]}, 10 if key == "recent" else 200]}}
    rest = {"$filter": {"input": {"$ifNull": ["$groups", []]},
                        "cond": {"$ne": ["$$this.name", {"$literal": change.name}]}}}
    if isinstance(change, RemoveGroup):
        return {"groups": rest}
    group = {"name": change.name, "ids": change.ids}
    return {"groups": {"$slice": [{"$concatArrays": [{"$literal": [group]}, rest]}, 50]}}


async def _collection():
    manager = await get_mongodb_manager()
    return (await manager.get_database())["agent_knowledge_preferences"]


def _response(row: dict | None):
    return {"code": 0, "data": {key: (row or {}).get(key, []) for key in ("favorites", "recent", "groups")}}


@router.get("")
async def read_preferences(user_id: str = Depends(get_current_user_id)):
    return _response(await (await _collection()).find_one({"_id": user_id}))


@router.patch("")
async def update_preferences(
    change: Favorite | Recent | SaveGroup | RemoveGroup,
    user_id: str = Depends(get_current_user_id),
):
    collection = await _collection()
    row = await collection.find_one_and_update(
        {"_id": user_id}, [{"$set": change_fields(change)}], upsert=True, return_document=ReturnDocument.AFTER,
    )
    return _response(row)
