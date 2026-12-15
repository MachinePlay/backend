"""GitHub OAuth login over signed-cookie sessions.

A known GitHub account logs straight in. An unknown one is stashed in the
session as ``pending_signup`` and sent to the frontend's ``/register`` page to
pick a handle, which is never overwritten from GitHub afterwards.
"""

import logging
import secrets
from collections.abc import MutableMapping
from typing import Any
from urllib.parse import urlencode

import httpx

from app.auth.schemas import PendingSignupOut
from app.config import settings
from app.documents import unique_or_conflict
from app.exceptions import AppException, AuthError, ConflictError
from app.users.models import User
from app.users.service import require_free_handle

logger = logging.getLogger(__name__)

GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USER_URL = "https://api.github.com/user"


Session = MutableMapping[str, Any]


def begin_github_login(session: Session) -> str:
    """Stash a CSRF ``state`` in the session, return GitHub's consent URL."""
    if not settings.github_client_id:
        raise AppException("GitHub OAuth is not configured (set GITHUB_CLIENT_ID)")

    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    query = urlencode(
        {
            "client_id": settings.github_client_id,
            "redirect_uri": settings.oauth_redirect_uri,
            "scope": "read:user",
            "state": state,
            "allow_signup": "true",
        }
    )
    return f"{GITHUB_AUTHORIZE_URL}?{query}"


async def _fetch_github_profile(code: str) -> dict[str, Any]:
    """Exchange the OAuth ``code`` for an access token and fetch the profile."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        token_resp = await client.post(
            GITHUB_TOKEN_URL,
            headers={"Accept": "application/json"},
            data={
                "client_id": settings.github_client_id,
                "client_secret": settings.github_client_secret,
                "code": code,
                "redirect_uri": settings.oauth_redirect_uri,
            },
        )
        token_resp.raise_for_status()
        access_token = token_resp.json().get("access_token")
        if not access_token:
            raise AuthError("failed to obtain access token from GitHub")

        user_resp = await client.get(
            GITHUB_USER_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/vnd.github+json",
            },
        )
        user_resp.raise_for_status()
        profile: dict[str, Any] = user_resp.json()
        return profile


async def complete_github_login(session: Session, code: str, state: str) -> str:
    """Handle the OAuth callback; returns the frontend URL to redirect to."""
    expected = session.pop("oauth_state", None)
    if not expected or not secrets.compare_digest(state, expected):
        raise AuthError("invalid oauth state")

    gh = await _fetch_github_profile(code)
    user = await User.find_one(User.github_id == gh["id"])
    if user is None:
        session["pending_signup"] = {
            "github_id": gh["id"],
            "login": gh["login"],
            "name": gh.get("name"),
            "avatar_url": gh.get("avatar_url", ""),
        }
        return f"{settings.frontend_url}/register"

    # The handle is never overwritten from GitHub.
    user.github_login = gh["login"]
    user.name = gh.get("name")
    user.avatar_url = gh.get("avatar_url", "")
    await user.save()

    session["user_id"] = str(user.id)
    return settings.frontend_url


def pending_signup(session: Session) -> PendingSignupOut:
    """The GitHub profile waiting on a handle, for the /register page."""
    pending = session.get("pending_signup")
    if not pending:
        raise AuthError("no signup in progress")
    return PendingSignupOut(
        suggested_login=pending["login"].lower(),
        name=pending.get("name"),
        avatar_url=pending.get("avatar_url", ""),
    )


async def register(session: Session, requested_login: str) -> User:
    """Complete a pending GitHub signup with the chosen handle and log it in."""
    pending = session.get("pending_signup")
    if not pending:
        raise AuthError("no signup in progress")

    login = requested_login.strip().lower()
    user = User(
        github_id=pending["github_id"],
        github_login=pending["login"],
        login=login,
        name=pending.get("name"),
        avatar_url=pending.get("avatar_url", ""),
    )
    try:
        await require_free_handle(login)
        with unique_or_conflict(f"handle {login!r} is already taken"):
            await user.insert()
        logger.info("registered new user login=%s id=%s", user.login, user.id)
    except ConflictError:
        # Another tab may have finished this signup already.
        existing = await User.find_one(User.github_id == pending["github_id"])
        if existing is None:
            raise
        user = existing

    session.pop("pending_signup", None)
    session["user_id"] = str(user.id)
    return user
