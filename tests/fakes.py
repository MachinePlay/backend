import asyncio

from fastapi import WebSocketDisconnect
from starlette.datastructures import URL


class FakeWS:
    """Minimal WebSocket double: hands back queued client messages in order,
    then raises WebSocketDisconnect (as Starlette does) to end the session,
    or with `hold` waits for the server to close it."""

    url = URL("ws://test/ws")

    def __init__(
        self, messages: list[str], authorization: str, *, hold: bool = False
    ) -> None:
        self._messages = list(messages)
        self.headers = {"Authorization": authorization}
        self.sent: list[str] = []
        self.closed: tuple[int, str | None] | None = None
        self._hold = hold
        self._closed = asyncio.Event()

    async def accept(self) -> None:
        pass

    async def receive_text(self) -> str:
        if self._messages:
            return self._messages.pop(0)
        if self._hold:
            await self._closed.wait()
        raise WebSocketDisconnect(code=1006)

    async def send_text(self, data: str) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.closed = (code, reason)
        self._closed.set()
