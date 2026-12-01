"""Live state of human games, in memory: who watches a game, and which host
plays its engine."""

import asyncio
from collections import deque
from uuid import UUID
from weakref import WeakValueDictionary

from machineplay import play_protocol as protocol
from machineplay.schemas import EngineInfoEvent, UciLine, UciLogEvent

from app.play.schemas import PlayEvent
from app.streaming.streams import Broadcast

type HostKey = tuple[UUID, str]


class Table(Broadcast[PlayEvent]):
    """One game's live side. Every change to the game holds `lock`."""

    UCI_TAIL = 200

    def __init__(self, game_id: UUID) -> None:
        super().__init__(label=f"play={game_id}", maxsize=256)
        self.game_id = game_id
        self.lock = asyncio.Lock()
        self.host: Host | None = None
        self.search: protocol.Search | None = None
        self.info: EngineInfoEvent | None = None
        self.error: str | None = None
        self.uci_lines: deque[UciLine] = deque(maxlen=self.UCI_TAIL)

    def broadcast(self, event: PlayEvent) -> None:
        if isinstance(event, UciLogEvent):
            self.uci_lines.extend(event.lines)
        elif isinstance(event, EngineInfoEvent):
            self.info = event
        self._publish(event)

    def start_search(self, search: protocol.Search) -> None:
        assert self.host is not None
        self.search, self.info, self.error = search, None, None
        self.host.send(search)

    def end_search(self, error: str | None = None) -> None:
        self.search, self.info, self.error = None, None, error

    def cancel_search(self) -> None:
        if self.search is not None and self.host is not None:
            self.host.send(protocol.Stop())
        self.end_search()


class Host:
    """A connected `machineplay play`, always at one table."""

    def __init__(self, key: HostKey, table: Table) -> None:
        self.key = key
        self.table = table
        # A string closes the session for good, with that reason.
        self.outbox: asyncio.Queue[protocol.BackendMessage | str] = asyncio.Queue()

    def send(self, message: protocol.BackendMessage) -> None:
        self.outbox.put_nowait(message)

    def move_to(self, table: Table) -> None:
        self.table.cancel_search()
        if self.table.host is self:
            self.table.host = None
        self.table = table
        table.host = self


# Weak: a table lives while a host, a watcher or a request holds it.
_tables: WeakValueDictionary[UUID, Table] = WeakValueDictionary()
_hosts: dict[HostKey, Host] = {}


def get_table(game_id: UUID) -> Table:
    table = _tables.get(game_id)
    if table is None:
        table = _tables[game_id] = Table(game_id)
    return table


def seat(key: HostKey, table: Table) -> Host:
    """Bring a host online, replacing one with the same key."""
    if (old := _hosts.get(key)) is not None:
        remove(old, "this engine is now played from another terminal")
    host = _hosts[key] = Host(key, table)
    table.host = host
    return host


def remove(host: Host, reason: str) -> bool:
    """Take a host offline; False if it already was."""
    if _hosts.get(host.key) is not host:
        return False
    del _hosts[host.key]
    if host.table.host is host:
        host.table.host = None
        host.table.end_search()
    host.outbox.put_nowait(reason)
    return True


def find_host(key: HostKey) -> Host | None:
    return _hosts.get(key)


def hosts_of(user_id: UUID) -> list[Host]:
    return [host for host in _hosts.values() if host.key[0] == user_id]
