import base64
import binascii
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request

from app.auth.tokens import user_from_auth_header, user_from_token
from app.exceptions import AuthError, ForbiddenError
from app.users.models import User


async def _user_from_bearer(request: Request) -> User | None:
    return await user_from_auth_header(request.headers.get("Authorization", ""))


async def get_current_user(request: Request) -> User | None:
    """Resolve the user from the browser session, falling back to a CLI token."""
    user_id = request.session.get("user_id")
    if user_id:
        return await User.get(UUID(user_id))
    return await _user_from_bearer(request)


async def require_user(
    user: Annotated[User | None, Depends(get_current_user)],
) -> User:
    if user is None:
        raise AuthError()
    return user


async def require_token_user(request: Request) -> User:
    """For CLI-facing endpoints, which have no browser session."""
    user = await _user_from_bearer(request)
    if user is None:
        raise AuthError("missing or invalid bearer token")
    return user


CurrentUser = Annotated[User, Depends(require_user)]
TokenUser = Annotated[User, Depends(require_token_user)]


async def require_admin(user: CurrentUser) -> User:
    if not user.is_admin:
        raise ForbiddenError("admins only")
    return user


async def user_from_basic(request: Request) -> User | None:
    """The ``mp_`` token ``docker login`` sends as the Basic password.

    None for anonymous pulls; 401s on credentials that don't resolve.
    """
    password = _basic_password(request)
    if password is None:
        return None
    user = await user_from_token(password)
    if user is None:
        raise AuthError("invalid registry credentials")
    return user


def _basic_password(request: Request) -> str | None:
    header = request.headers.get("Authorization", "")
    scheme, _, encoded = header.partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return None
    try:
        decoded = base64.b64decode(encoded).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    _, _, password = decoded.partition(":")
    return password or None
