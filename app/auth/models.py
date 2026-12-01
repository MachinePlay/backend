from datetime import datetime
from typing import Annotated

from beanie import Indexed, Link
from pydantic import Field

from app.documents import UUIDDocument, utcnow
from app.users.models import User


class ApiToken(UUIDDocument):
    user: Link[User]
    # sha256 hex; the plaintext is shown to the user once and never stored.
    token_hash: Annotated[str, Indexed(unique=True)]
    # Kept for display ("mp_ab12cd…").
    prefix: str
    created_at: datetime = Field(default_factory=utcnow)
    last_used_at: datetime | None = None
