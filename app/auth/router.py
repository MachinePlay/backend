from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from app.auth import github, tokens
from app.auth.dependencies import CurrentUser
from app.auth.models import ApiToken
from app.auth.schemas import (
    ApiTokenOut,
    HandleCheckOut,
    PendingSignupOut,
    RegisterRequest,
    TokenOut,
)
from app.exceptions import ConflictError, InvalidError
from app.users import service as users
from app.users.models import User
from app.users.schemas import UserOut

router = APIRouter(tags=["Auth & account"])


@router.get("/auth/github/login")
async def github_login(request: Request) -> RedirectResponse:
    return RedirectResponse(github.begin_github_login(request.session))


@router.get("/auth/github/callback")
async def github_callback(request: Request, code: str, state: str) -> RedirectResponse:
    return RedirectResponse(
        await github.complete_github_login(request.session, code, state)
    )


@router.get("/auth/pending", response_model=PendingSignupOut)
async def pending_signup(request: Request) -> PendingSignupOut:
    """The GitHub profile waiting on a handle, for the /register page."""
    return github.pending_signup(request.session)


@router.get("/auth/handle/{login}", response_model=HandleCheckOut)
async def check_handle(login: str) -> HandleCheckOut:
    """Whether a handle is free to register, for the /register page."""
    try:
        await users.require_free_handle(login.strip().lower())
    except (InvalidError, ConflictError) as problem:
        return HandleCheckOut(available=False, reason=problem.message)
    return HandleCheckOut(available=True)


@router.post("/auth/register", response_model=UserOut)
async def register(request: Request, payload: RegisterRequest) -> User:
    """Complete a pending GitHub signup with the chosen handle."""
    return await github.register(request.session, payload.login)


@router.post("/auth/logout", status_code=204)
async def logout(request: Request) -> None:
    request.session.clear()


@router.post("/me/tokens", response_model=TokenOut)
async def create_token(user: CurrentUser) -> TokenOut:
    """Mint a CLI API token for the logged-in user (shown once)."""
    return TokenOut(token=await tokens.mint_token(user))


@router.get("/me/tokens", response_model=list[ApiTokenOut])
async def list_tokens(user: CurrentUser) -> list[ApiToken]:
    """The logged-in user's API tokens (prefix + timestamps, never plaintext)."""
    return await tokens.list_tokens(user)


@router.delete("/me/tokens/{token_id}", status_code=204)
async def revoke_token(token_id: UUID, user: CurrentUser) -> None:
    await tokens.revoke_token(user, token_id)
