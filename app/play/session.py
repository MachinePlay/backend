"""The `/play/ws` session: one connected `machineplay play`."""

import asyncio
import logging

from fastapi import WebSocket, WebSocketDisconnect
from machineplay import play_protocol as protocol

from app.auth import tokens
from app.play import service as play

logger = logging.getLogger(__name__)

MIN_PROTOCOL = 1


async def host_session(ws: WebSocket) -> None:
    # Authenticate before accept, so a bad token is a 403, not a closed socket.
    user = await tokens.user_from_auth_header(ws.headers.get("Authorization", ""))
    if user is None:
        await ws.close(code=1008)
        return

    await ws.accept()
    try:
        hello = protocol.parse_host(await ws.receive_text())
    except WebSocketDisconnect:
        return
    if not isinstance(hello, protocol.Hello) or hello.protocol < MIN_PROTOCOL:
        await ws.close(protocol.REFUSED, "this machineplay is too old: upgrade it")
        return

    host = await play.connect_host(user, hello.name)
    logger.info("play host connected user=%s engine=%s", user.login, hello.name)

    async def receiver() -> None:
        while True:
            message = protocol.parse_host(await ws.receive_text())
            if message is None:
                logger.info("skipped a message from play host %s", host.key)
                continue
            await play.on_message(host, message)

    async def sender() -> None:
        while not isinstance(message := await host.outbox.get(), str):
            await ws.send_text(message.model_dump_json())
        await ws.close(protocol.REFUSED, message)

    tasks = [asyncio.create_task(receiver()), asyncio.create_task(sender())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except WebSocketDisconnect:
        logger.info("play host disconnected user=%s", user.login)
    finally:
        for task in tasks:
            task.cancel()
        await play.disconnect_host(host)
