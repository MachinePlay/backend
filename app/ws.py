"""What `/ws` and `/play/ws` share: auth, the hello, the receive and send loops."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from fastapi import WebSocket, WebSocketDisconnect
from machineplay.schemas import REFUSED, ClientHello, protocol_tuple
from pydantic import BaseModel, ValidationError

from app.auth import tokens
from app.users.models import User

logger = logging.getLogger(__name__)

HELLO_TIMEOUT = 10.0
# The oldest protocol either socket serves (STREAMING.md, P7 and P9).
MIN_PROTOCOL = "1.0"
UPGRADE = "this machineplay is too old: upgrade it"


class Outbox[M: BaseModel](asyncio.Queue[M | str]):
    """What the session sends; a string closes it for good, with that reason."""

    def send(self, message: M) -> None:
        self.put_nowait(message)

    def close(self, reason: str) -> None:
        self.put_nowait(reason)


async def accept[H: ClientHello](
    ws: WebSocket, hello: type[H]
) -> tuple[User, H] | None:
    """Authenticate, accept and read the hello; None once the socket is closed."""
    # Before accept, so a bad token is a 403, not a closed socket.
    user = await tokens.user_from_auth_header(ws.headers.get("Authorization", ""))
    if user is None:
        logger.warning("%s rejected: missing or invalid bearer token", ws.url.path)
        await ws.close(code=1008)
        return None

    await ws.accept()
    try:
        async with asyncio.timeout(HELLO_TIMEOUT):
            text = await ws.receive_text()
    except WebSocketDisconnect:
        return None
    except TimeoutError:
        await ws.close(1008, "no hello")
        return None
    try:
        message = hello.model_validate_json(text)
    except ValidationError:
        # Includes a hello with no protocol: what 0.3.0 and older send.
        message = None
    if message is None or protocol_tuple(message.protocol) < protocol_tuple(
        MIN_PROTOCOL
    ):
        await ws.close(REFUSED, UPGRADE)
        return None
    return user, message


async def serve[M: BaseModel](
    ws: WebSocket,
    outbox: Outbox[M],
    receive: Callable[[str], Awaitable[bool]],
) -> None:
    """Receive and send until the client leaves or the outbox closes the session.
    `receive` returns False for a message it doesn't know, which is skipped."""

    async def receiver() -> None:
        while True:
            if not await receive(await ws.receive_text()):
                logger.info("%s: skipped an unknown message", ws.url.path)

    async def sender() -> None:
        while not isinstance(message := await outbox.get(), str):
            await ws.send_text(message.model_dump_json())
        await ws.close(REFUSED, message)

    tasks = [asyncio.create_task(receiver()), asyncio.create_task(sender())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except WebSocketDisconnect:
        pass
    finally:
        for task in tasks:
            task.cancel()
