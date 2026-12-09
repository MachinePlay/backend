from datetime import date, datetime, timedelta
from typing import Annotated
from uuid import UUID

from machineplay.uci import EngineOption
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from app.documents import utcnow
from app.fields import Description, matching, stripped
from app.games.schemas import GameOut
from app.ratings.models import Rating, RatingCategory
from app.schemas import ResponseModel

MAX_TAGS = 10


def normalize_tags(tags: list[str]) -> list[str]:
    """Drop blanks and duplicates, keeping order."""
    tags = list(dict.fromkeys(filter(None, tags)))
    if len(tags) > MAX_TAGS:
        raise ValueError(f"at most {MAX_TAGS} tags per engine")
    return tags


Lowercase = StringConstraints(strip_whitespace=True, to_lower=True)

# Engine names live in URLs and docker repository paths.
EngineName = Annotated[
    str,
    Lowercase,
    matching(
        r"[a-z0-9](?:[._-]?[a-z0-9]){0,63}",
        "engine name must be 1-64 characters: a-z, 0-9 and single "
        "interior separators (. _ -)",
    ),
]

# Docker's tag grammar, capped at 64 chars. `machineplay upload` checks the same.
VersionLabel = Annotated[
    str,
    stripped(),
    matching(
        r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}",
        "version must be 1-64 characters of letters, digits, '.', '_' and '-', "
        "starting with a letter, digit or '_'",
    ),
]

# `+`/`#` allowed for "c++" and "c#"; blanks are for `normalize_tags` to drop.
Tag = Annotated[
    str,
    Lowercase,
    matching(
        r"(?:[a-z0-9+#](?:[._-]?[a-z0-9+#]){0,23})?",
        "invalid tag {!r}: tags are 1-24 characters of a-z, 0-9, + and #, with "
        "single interior separators (. _ -)",
    ),
]
Tags = Annotated[list[Tag], AfterValidator(normalize_tags)]

Author = Annotated[str, stripped(max_length=100)]
License = Annotated[str, stripped(max_length=64)]
SourceUrl = Annotated[
    str,
    stripped(max_length=300),
    matching(r"(https?://[^\s/]+\S*)?", "source URL must be an http(s) link"),
]


def _not_future(day: date) -> date:
    # A day of slack: the owner's "today" can be ahead of UTC.
    if day > utcnow().date() + timedelta(days=1):
        raise ValueError("release date can't be in the future")
    return day


ReleaseDate = Annotated[date, AfterValidator(_not_future)]

Digest = Annotated[
    str,
    stripped(),
    matching(r"sha256:[0-9a-f]{64}", "digest must be 'sha256:' and 64 hex digits"),
]


class EngineOut(ResponseModel):
    id: UUID
    name: str
    description: str
    tags: list[str]
    owner_login: str
    created_at: datetime
    version_count: int = 0
    # The latest version's, and how far each moved in the last 7 days.
    ratings: dict[RatingCategory, Rating] = Field(default_factory=dict)
    week_delta: dict[RatingCategory, float] = Field(default_factory=dict)
    # Finished games, across all versions.
    games_played: int = 0
    wins: int = 0
    draws: int = 0
    losses: int = 0
    # Started, so a game in progress counts.
    last_game_at: datetime | None = None


class EngineVersionOut(ResponseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    version: str
    size_bytes: int
    # Compressed, as a runner pulls it; None when the registry never said.
    download_bytes: int | None = None
    # The blobs no older version of the engine has: what this version costs
    # the registry.
    new_bytes: int | None = None
    image_repository: str
    image_digest: str
    options: list[EngineOption]
    ratings: dict[RatingCategory, Rating]
    released_on: date
    created_at: datetime


class EngineDetailOut(EngineOut):
    author: str
    source_url: str
    license: str
    # Newest release first.
    versions: list[EngineVersionOut]
    # Distinct registry blobs across the versions.
    stored_bytes: int
    games: list[GameOut]


class EngineUpdateRequest(BaseModel):
    # Omitted fields are left unchanged; `tags` replaces the whole list.
    name: EngineName | None = None
    description: Description | None = None
    tags: Tags | None = None
    # "" clears.
    author: Author | None = None
    source_url: SourceUrl | None = None
    license: License | None = None


class EngineTransferRequest(BaseModel):
    new_owner: Annotated[str, Lowercase]


class EngineVersionUpdateRequest(BaseModel):
    # Renaming only moves the label: games and tournaments keep the string they
    # recorded.
    version: VersionLabel | None = None
    released_on: ReleaseDate | None = None


class EngineRegisterRequest(BaseModel):
    name: EngineName
    version: VersionLabel
    # e.g. "alice/myengine", no host or tag.
    repository: Annotated[str, Lowercase, Field(max_length=255)]
    digest: Digest
    # Up to 1 TiB; Mongo can't store past an int64.
    size_bytes: int = Field(default=0, ge=0, le=2**40)
    options: Annotated[list[EngineOption], Field(max_length=500)]
    # Omitted: the upload day.
    released_on: ReleaseDate | None = None


class EngineRegisterResponse(ResponseModel):
    engine_id: UUID
    name: str
    owner_login: str
    version: str
    url: str
