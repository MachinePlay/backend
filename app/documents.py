from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from beanie import Document, Link
from beanie.odm.fields import ExpressionField
from pydantic import Field
from pymongo.errors import DuplicateKeyError

from app.exceptions import ConflictError


def utcnow() -> datetime:
    return datetime.now(UTC)


class UUIDDocument(Document):
    id: UUID = Field(default_factory=uuid4)  # type: ignore[assignment]


@contextmanager
def unique_or_conflict(message: str) -> Iterator[None]:
    """Around a write: a unique index's refusal becomes a ConflictError."""
    try:
        yield
    except DuplicateKeyError as exc:
        raise ConflictError(message) from exc


def ref_id(link: Link[Any] | Document) -> UUID:
    """The id a Link points at. Unfetched it is a Link; on a doc built in this
    process it is still the Document that was assigned."""
    if isinstance(link, Link):
        return cast(UUID, link.ref.id)
    return cast(UUID, link.id)


def ref_field(field: Link[Any] | None) -> ExpressionField:
    """`ref_field(Engine.owner) == uid` queries "owner.$id"; mypy rejects the
    `Engine.owner.id` Beanie supports."""
    return cast(ExpressionField, cast(Any, field).id)
