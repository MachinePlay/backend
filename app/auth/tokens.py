import hashlib
import logging
import secrets
from datetime import timedelta
from uuid import UUID

from app.auth.models import ApiToken
from app.documents import ref_field, ref_id, utcnow
from app.exceptions import NotFoundError
from app.users.models import User

logger = logging.getLogger(__name__)


def _hash_token(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode()).hexdigest()


async def mint_token(user: User) -> str:
    """Create a new API token for ``user`` and return its plaintext (once)."""
    plaintext = "mp_" + secrets.token_urlsafe(32)
    await ApiToken(
        user=user,
        token_hash=_hash_token(plaintext),
        prefix=plaintext[:11],
    ).insert()
    logger.info("minted api token for user=%s", user.login)
    return plaintext


async def list_tokens(user: User) -> list[ApiToken]:
    return (
        await ApiToken.find(ref_field(ApiToken.user) == user.id)
        .sort("-created_at")
        .to_list()
    )


async def revoke_token(user: User, token_id: UUID) -> None:
    token = await ApiToken.get(token_id)
    if token is None or ref_id(token.user) != user.id:
        raise NotFoundError("token not found")
    await token.delete()
    logger.info("revoked api token %s for user=%s", token.prefix, user.login)


# Bursts of authenticated requests write last_used_at once per interval, not
# once per request; the token UI only needs minute granularity.
LAST_USED_THROTTLE = timedelta(seconds=60)


async def user_from_token(plaintext: str) -> User | None:
    if not plaintext:
        return None
    token = await ApiToken.find_one(ApiToken.token_hash == _hash_token(plaintext))
    if token is None:
        return None
    await _touch_last_used(token)
    return await User.get(ref_id(token.user))


async def _touch_last_used(token: ApiToken) -> None:
    now = utcnow()
    if token.last_used_at is not None and now - token.last_used_at < LAST_USED_THROTTLE:
        return
    await token.set({ApiToken.last_used_at: now})


async def user_from_auth_header(header: str) -> User | None:
    """Takes the raw header so the runner WebSocket handshake can share it."""
    scheme, _, plaintext = header.partition(" ")
    if scheme.lower() != "bearer" or not plaintext:
        return None
    return await user_from_token(plaintext)
