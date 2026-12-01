from fastapi import APIRouter, Request

from app.auth.dependencies import CurrentUser
from app.users import deletion, profile
from app.users.models import User
from app.users.schemas import UserOut, UserProfileOut

router = APIRouter()


@router.get("/me", tags=["Auth & account"], response_model=UserOut)
async def me(user: CurrentUser) -> User:
    return user


@router.delete("/me", tags=["Auth & account"], status_code=204)
async def delete_account(request: Request, user: CurrentUser) -> None:
    """Delete the logged-in account: engines, versions and images go, live games
    and tournaments are ended, played history stays."""
    await deletion.delete_account(user)
    request.session.clear()


@router.get("/user/{login}", tags=["Profiles"], response_model=UserProfileOut)
async def user_profile(login: str) -> UserProfileOut:
    """Public profile: the user, their engines, and those engines' games."""
    return await profile.profile(login)
