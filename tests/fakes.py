import asyncio

from fastapi import WebSocketDisconnect
from starlette.datastructures import URL


class FakeWS:
    """Minimal WebSocket double: hands back queued client messages in order,
    then raises WebSocketDisconnect (as Starlette does) to end the session,
    or with `hold` waits for more (`push`), a `drop` or the server's close."""

    url = URL("ws://test/ws")

    def __init__(
        self, messages: list[str], authorization: str, *, hold: bool = False
    ) -> None:
        self.headers = {"Authorization": authorization}
        self.sent: list[str] = []
        self.closed: tuple[int, str | None] | None = None
        # None ends the session.
        self._inbox: asyncio.Queue[str | None] = asyncio.Queue()
        for message in messages:
            self.push(message)
        if not hold:
            self.drop()

    def push(self, message: str) -> None:
        self._inbox.put_nowait(message)

    def drop(self) -> None:
        self._inbox.put_nowait(None)

    async def accept(self) -> None:
        pass

    async def receive_text(self) -> str:
        message = await self._inbox.get()
        if message is None:
            self._inbox.put_nowait(None)
            raise WebSocketDisconnect(code=1006)
        return message

    async def send_text(self, data: str) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.closed = (code, reason)
        self.drop()
