"""Drop User's unique github_id index so the app rebuilds it partial: service
accounts have no GitHub id."""

from typing import Any

from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import OperationFailure


async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None:
    try:
        await database["User"].drop_index("github_id_1")
    except OperationFailure as exc:
        if exc.code != 27:  # IndexNotFound
            raise
    print("User: github_id index dropped")
