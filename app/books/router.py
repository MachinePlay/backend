from fastapi import APIRouter

from app.books import service as books
from app.books.schemas import BookOut

router = APIRouter(tags=["Opening books"])


@router.get("/book", response_model=list[BookOut])
async def list_books() -> list[BookOut]:
    """Opening books; pass a `slug` as `book` when starting a game or
    tournament, or `"none"` for the initial position."""
    return [
        BookOut(
            slug=b.slug,
            name=b.name,
            description=b.description,
            source=b.source,
            plies=b.plies,
            lines=len(b.lines),
        )
        for b in await books.list_books()
    ]
