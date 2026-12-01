from pydantic import BaseModel


class RebuildRatingsOut(BaseModel):
    games: int
