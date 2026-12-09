from enum import StrEnum

from pydantic import BaseModel

from app.ratings import glicko2


class RatingCategory(StrEnum):
    ULTRABULLET = "ultrabullet"
    BULLET = "bullet"
    BLITZ = "blitz"
    RAPID = "rapid"
    CLASSICAL = "classical"


class Rating(BaseModel):
    """Glicko-2 on the display scale: `phi` is the rating deviation (RD)."""

    mu: float
    phi: float
    sigma: float
    games: int

    @classmethod
    def initial(cls) -> "Rating":
        return cls(mu=glicko2.MU, phi=glicko2.PHI, sigma=glicko2.SIGMA, games=0)


class RatingChange(BaseModel):
    before: float
    after: float
