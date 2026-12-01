from datetime import datetime
from typing import Annotated

from beanie import Indexed
from pydantic import Field

from app.documents import UUIDDocument, utcnow


class Book(UUIDDocument):
    """An opening book: short lines of UCI moves games are dealt to start from.

    Lines start from the standard position, never a FEN: a position book makes
    fastchess send `position fen …`, which the starter engine, the runner's
    board and the frontend's replay can't start from. Seeded from `books/` and
    referenced by `slug`, which survives a re-seed.
    """

    slug: Annotated[str, Indexed(unique=True)]
    name: str
    description: str
    # Attribution for the book's page.
    source: str = ""
    # How deep the lines are walked; a line may be shorter where the book ran out.
    plies: int
    lines: list[list[str]] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)
