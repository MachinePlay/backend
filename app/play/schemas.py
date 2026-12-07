from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from machineplay.schemas import SearchInfo
from pydantic import BaseModel, ConfigDict, Field

from app.games.models import GameStatus
from app.play.models import Side
from app.schemas import ResponseModel
from app.streaming.schemas import EngineInfoEvent, UciLogEvent


class HumanGameOut(ResponseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    owner_id: UUID
    owner_login: str
    engine_name: str
    human_side: Side
    status: GameStatus
    result: str | None
    reason: str | None
    moves: list[str]
    evals: list[SearchInfo | None]
    created_at: datetime
    ended_at: datetime | None
    # Live: whether `machineplay play` is connected, whether its engine is
    # searching, and why its last search gave no move.
    online: bool = False
    thinking: bool = False
    error: str | None = None


class PlayStateEvent(ResponseModel):
    """The whole game, sent on every change."""

    type: Literal["state"] = "state"
    game: HumanGameOut


PlayEvent = Annotated[
    PlayStateEvent | EngineInfoEvent | UciLogEvent, Field(discriminator="type")
]


class MoveRequest(BaseModel):
    uci: str
    # Plies before this move, so a stale page can't move in a newer position.
    ply: int


class NewGameRequest(BaseModel):
    human_side: Side


class NewGameResponse(ResponseModel):
    id: UUID
