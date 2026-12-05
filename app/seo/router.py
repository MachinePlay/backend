import asyncio
from uuid import UUID

from fastapi import APIRouter, Response

from app.seo import og, sitemap

router = APIRouter(include_in_schema=False)

XML = "application/xml"


@router.get("/sitemap.xml")
async def sitemap_xml() -> Response:
    return Response(await sitemap.sitemap(), media_type=XML, headers=_cache(3600))


@router.get("/sitemap-{part}.xml")
async def sitemap_part(part: int) -> Response:
    return Response(await sitemap.sitemap(part), media_type=XML, headers=_cache(3600))


@router.get("/og/game/{game_id}.png")
async def game_image(game_id: UUID, ply: int | None = None) -> Response:
    """The position after `ply` plies, or the latest one."""
    moves, final = await og.game_board(game_id, ply)
    png = await asyncio.to_thread(og.board_png, moves)
    return Response(png, media_type="image/png", headers=_cache(None if final else 30))


def _cache(seconds: int | None) -> dict[str, str]:
    """`None` caches forever."""
    if seconds is None:
        return {"Cache-Control": "public, max-age=31536000, immutable"}
    return {"Cache-Control": f"public, max-age={seconds}"}
