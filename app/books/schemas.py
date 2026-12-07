from app.schemas import ResponseModel


class BookOut(ResponseModel):
    """One opening book in the catalog; `lines` is a count."""

    slug: str
    name: str
    description: str
    source: str
    plies: int
    lines: int
