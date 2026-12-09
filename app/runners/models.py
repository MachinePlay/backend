from datetime import datetime

from beanie import Link
from machineplay.schemas import HardwareInfo
from pydantic import Field

from app.documents import UUIDDocument, utcnow
from app.users.models import User


class Runner(UUIDDocument):
    # Survives disconnects; live state is in RunnerConnection (connections.py).
    owner: Link[User]
    owner_login: str
    # Seeded from the runner's hostname on first connect; owner-editable after.
    name: str
    description: str = ""
    # Last reported in the runner's hello; shown while it is offline.
    max_games: int = 0
    # MiB its engines may hold together; None before protocol 1.3.
    engine_memory_mb: int | None = None
    hardware: HardwareInfo | None = None
    protocol: str | None = None
    # The machineplay package's.
    version: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    last_seen_at: datetime | None = None
