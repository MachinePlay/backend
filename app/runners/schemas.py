from datetime import datetime
from typing import Annotated
from uuid import UUID

from machineplay.schemas import HardwareInfo
from pydantic import BaseModel

from app.fields import Description, stripped
from app.games.schemas import GameOut
from app.schemas import ResponseModel


class RunnerTelemetry(ResponseModel):
    cpu_percent: float
    ram_used_bytes: int
    ram_percent: float


class RunnerOut(ResponseModel):
    # `runner_id`, not `id`, to match StartGameRequest.
    runner_id: UUID
    name: str
    description: str
    owner_login: str
    online: bool
    # Online, finishing its games before it stops; it takes no new ones.
    draining: bool = False
    max_games: int
    # MiB its engines may hold together; None: unbounded, an older runner.
    engine_memory_mb: int | None = None
    active_games: int = 0
    last_seen_at: datetime | None = None
    # `telemetry` is the last live sample, present only while online.
    hardware: HardwareInfo | None = None
    protocol: str | None = None
    version: str | None = None
    telemetry: RunnerTelemetry | None = None
    games_played: int = 0


class RunnerDetailOut(RunnerOut):
    playing: list[GameOut]
    recent: list[GameOut]


class RunnerLiveEvent(ResponseModel):
    """One runner's live status, pushed over the /stream/runners SSE feed on
    connect, on each telemetry sample, and on disconnect."""

    runner_id: UUID
    online: bool
    draining: bool = False
    active_games: int
    telemetry: RunnerTelemetry | None = None


class RunnerUpdateRequest(BaseModel):
    # Omitted fields are left unchanged.
    name: Annotated[str, stripped(min_length=1, max_length=64)] | None = None
    description: Description | None = None
