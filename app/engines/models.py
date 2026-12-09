from datetime import date, datetime
from typing import ClassVar

from beanie import Link, SortDirection
from machineplay.uci import EngineOption
from pydantic import Field
from pymongo import ASCENDING, IndexModel

from app.documents import UUIDDocument, utcnow
from app.ratings.models import Rating, RatingCategory
from app.users.models import User


class Engine(UUIDDocument):
    name: str
    description: str = ""
    # Free-form keywords ("python", "mcts"), normalized in schemas.py.
    tags: list[str] = Field(default_factory=list)
    # owner_login is denormalized for display.
    owner: Link[User]
    owner_login: str
    # Credit for the engine's maker: the owner may only have packaged it.
    author: str = ""
    source_url: str = ""
    license: str = ""
    created_at: datetime = Field(default_factory=utcnow)

    class Settings:
        # The unique key is on the link's target id, stored at "owner.$id".
        indexes: ClassVar[list[str | IndexModel]] = [
            IndexModel([("owner.$id", ASCENDING), ("name", ASCENDING)], unique=True)
        ]


# "Latest" is the newest release, so a backport uploaded later doesn't take over.
NEWEST_FIRST = [
    ("released_on", SortDirection.DESCENDING),
    ("created_at", SortDirection.DESCENDING),
]


class EngineVersion(UUIDDocument):
    engine: Link[Engine]
    version: str
    # The runner pulls `{registry_host}/{image_repository}@{image_digest}`,
    # e.g. repository "alice/myengine".
    image_repository: str
    image_digest: str
    # Unpacked, as the uploader's docker reported it.
    size_bytes: int = 0
    # Compressed size of each registry blob (config and layers) by digest,
    # read from the manifest at registration. Versions share blobs.
    blobs: dict[str, int] = Field(default_factory=dict)
    # Declared in its reply to `uci`, as the upload's smoke test read it.
    options: list[EngineOption]
    # Only categories the version has rated games in.
    ratings: dict[RatingCategory, Rating] = Field(default_factory=dict)
    released_on: date = Field(default_factory=lambda: utcnow().date())
    created_at: datetime = Field(default_factory=utcnow)

    class Settings:
        indexes: ClassVar[list[str | IndexModel]] = [
            IndexModel(
                [("engine.$id", ASCENDING), ("version", ASCENDING)], unique=True
            ),
            IndexModel([("engine.$id", ASCENDING), *NEWEST_FIRST]),
        ]
