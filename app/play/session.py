"""The `/play/ws` session: one connected `machineplay play`."""

import logging

from fastapi import WebSocket
from machineplay import play_protocol as protocol

from app import ws as app_ws
from app.play import service as play

logger = logging.getLogger(__name__)

MIN_PROTOCOL = 1


async def host_session(ws: WebSocket) -> None:
    opened = await app_ws.accept(
        ws, protocol.Hello, lambda hello: hello.protocol >= MIN_PROTOCOL
    )
    if opened is None:
        return
    user, hello = opened

    host = await play.connect_host(user, hello.name)
    logger.info("play host connected user=%s engine=%s", user.login, hello.name)

    async def receive(text: str) -> bool:
        if (message := protocol.parse_host(text)) is None:
            return False
        await play.on_message(host, message)
        return True

    try:
        await app_ws.serve(ws, host.outbox, receive)
        logger.info("play host disconnected user=%s", user.login)
    finally:
        await play.disconnect_host(host)
