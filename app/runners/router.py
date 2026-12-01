from uuid import UUID

from fastapi import APIRouter

from app.auth.dependencies import CurrentUser
from app.runners import service as runners
from app.runners.schemas import RunnerDetailOut, RunnerOut, RunnerUpdateRequest

router = APIRouter(tags=["Runners"])


@router.get("/runners", response_model=list[RunnerOut])
async def list_runners() -> list[RunnerOut]:
    """All registered runners, durable metadata joined with live online status."""
    return await runners.list_runners()


@router.get("/runner/{runner_id}", response_model=RunnerDetailOut)
async def get_runner(runner_id: UUID) -> RunnerDetailOut:
    """One runner's durable metadata, live status, and its playing and
    recently finished games."""
    return await runners.runner_detail(runner_id)


@router.patch("/runner/{runner_id}", response_model=RunnerOut)
async def update_runner(
    runner_id: UUID,
    payload: RunnerUpdateRequest,
    user: CurrentUser,
) -> RunnerOut:
    """Edit a runner's name/description (owner only)."""
    return await runners.edit_runner(user, runner_id, payload)
