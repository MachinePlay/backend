import re

from app.exceptions import ConflictError, InvalidError, NotFoundError
from app.users.models import User

# Handles are the registry namespace and the profile URL at the frontend root,
# so every top-level frontend route must be reserved.
HANDLE_RE = re.compile(r"^[a-z0-9](?:-?[a-z0-9]){0,31}$")
RESERVED_HANDLES = {
    # frontend routes
    "cli",
    "docs",
    "engine",
    "game",
    "play",
    "register",
    "runners",
    "tournament",
    # api, infra and spares
    "about",
    "admin",
    "api",
    "assets",
    "auth",
    "blog",
    "help",
    "login",
    "logout",
    "machineplay",
    "me",
    "registry",
    "settings",
    "static",
    "stream",
    "u",
    "www",
}


async def find_by_login(login: str) -> User | None:
    # Handles are stored lowercase.
    return await User.find_one(User.login == login.lower())


async def by_login(login: str) -> User:
    user = await find_by_login(login)
    if user is None:
        raise NotFoundError("user not found")
    return user


async def require_free_handle(login: str) -> None:
    """Raise unless `login` (already lowercased) can be registered."""
    if not HANDLE_RE.fullmatch(login):
        raise InvalidError(
            "handle must be 1-32 characters: a-z, 0-9 and single hyphens, "
            "starting and ending with a letter or digit"
        )
    if login in RESERVED_HANDLES:
        raise ConflictError(f"handle {login!r} is reserved")
    if await find_by_login(login) is not None:
        raise ConflictError(f"handle {login!r} is already taken")
