from pydantic import BaseModel


class BookOut(BaseModel):
    """One opening book in the catalog; `lines` is a count."""

    slug: str
    name: str
    description: str
    source: str
    plies: int
    lines: int
