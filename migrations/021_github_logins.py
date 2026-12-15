"""Record each user's GitHub login, looked up by id. Best effort: GitHub allows
60 anonymous lookups an hour, and a user it misses gets theirs at next sign-in."""

from typing import Any

import httpx
from pymongo.asynchronous.database import AsyncDatabase


async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None:
    users = database["User"]
    query = {"github_id": {"$type": "number"}, "github_login": None}
    async with httpx.AsyncClient(timeout=10.0) as client:
        async for user in users.find(query):
            try:
                resp = await client.get(
                    f"https://api.github.com/user/{user['github_id']}",
                    headers={"Accept": "application/vnd.github+json"},
                )
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                print(f"User {user['login']}: no GitHub login ({exc})")
                continue
            login = resp.json()["login"]
            await users.update_one(
                {"_id": user["_id"]}, {"$set": {"github_login": login}}
            )
            print(f"User {user['login']}: GitHub login {login}")
