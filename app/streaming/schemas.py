from uuid import UUID

from machineplay.schemas import GameStreamEvent
from pydantic import BaseModel


class LiveStreamEvent(BaseModel):
    game_id: UUID
    event: GameStreamEvent
