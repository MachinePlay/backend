"""What browsers get over SSE. The backend's own, so it can change without
touching the runner protocol. A `ply` means what it means there."""

from typing import Annotated, Literal
from uuid import UUID

from machineplay.schemas import SearchInfo, UciLine
from pydantic import Field

from app.games.models import Game, GameStatus
from app.schemas import ResponseModel


class GameStartEvent(ResponseModel):
    type: Literal["game_start"] = "game_start"
    white_name: str
    black_name: str


class SnapshotEvent(ResponseModel):
    type: Literal["snapshot"] = "snapshot"
    fen: str
    ply: int
    white_name: str
    black_name: str
    moves: list[str]
    # Parallel to `moves`.
    evals: list[SearchInfo | None] = Field(default_factory=list)
    white_clock: float
    black_clock: float
    result: str | None
    status: GameStatus


class MoveEvent(ResponseModel):
    type: Literal["move"] = "move"
    ply: int
    uci: str
    san: str
    fen: str
    white_clock: float
    black_clock: float
    analysis: SearchInfo | None = None


class EngineInfoEvent(ResponseModel):
    """A search in progress, never persisted."""

    type: Literal["engine_info"] = "engine_info"
    side: Literal["white", "black"]
    ply: int
    info: SearchInfo


class UciLogEvent(ResponseModel):
    type: Literal["uci_log"] = "uci_log"
    lines: list[UciLine]


class GameEndEvent(ResponseModel):
    type: Literal["game_end"] = "game_end"
    result: str | None
    pgn: str | None = None
    status: GameStatus = GameStatus.ENDED
    # "time forfeit", "cancelled", …
    reason: str | None = None


GameStreamEvent = Annotated[
    GameStartEvent
    | SnapshotEvent
    | MoveEvent
    | EngineInfoEvent
    | UciLogEvent
    | GameEndEvent,
    Field(discriminator="type"),
]


class LiveStreamEvent(ResponseModel):
    game_id: UUID
    event: GameStreamEvent


def snapshot_event(doc: Game) -> SnapshotEvent:
    """The full current state, for bootstrapping a subscriber."""
    return SnapshotEvent(
        fen=doc.fen,
        ply=len(doc.moves),
        white_name=doc.white_name,
        black_name=doc.black_name,
        moves=doc.moves,
        evals=doc.evals,
        white_clock=doc.white_clock,
        black_clock=doc.black_clock,
        result=doc.result,
        status=doc.status,
    )
