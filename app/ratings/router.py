from fastapi import APIRouter, Depends

from app.auth.dependencies import require_admin
from app.ratings import service as ratings
from app.ratings.schemas import RebuildRatingsOut

router = APIRouter(tags=["Admin"], dependencies=[Depends(require_admin)])


@router.post("/admin/ratings/rebuild", response_model=RebuildRatingsOut)
async def rebuild_ratings() -> RebuildRatingsOut:
    """Forget every rating and replay all rated games in end order."""
    return RebuildRatingsOut(games=await ratings.rebuild())
