from datetime import datetime
from typing import Annotated, ClassVar

from beanie import Indexed
from pydantic import Field
from pymongo import ASCENDING, IndexModel

from app.documents import UUIDDocument, utcnow


class User(UUIDDocument):
    # None for a service account (`python -m app.service_account`), which
    # nobody signs in to.
    github_id: int | None = None
    # Refreshed at each sign-in: GitHub logins can be renamed.
    github_login: str | None = None
    login: Annotated[str, Indexed(unique=True)]
    name: str | None = None
    avatar_url: str = ""
    is_admin: bool = False
    created_at: datetime = Field(default_factory=utcnow)

    class Settings:
        indexes: ClassVar[list[str | IndexModel]] = [
            IndexModel(
                [("github_id", ASCENDING)],
                unique=True,
                partialFilterExpression={"github_id": {"$type": "number"}},
            )
        ]
