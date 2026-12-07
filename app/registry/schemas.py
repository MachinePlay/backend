from app.schemas import ResponseModel


class RegistryTokenOut(ResponseModel):
    """Docker Registry v2 token response (`GET /registry/token`)."""

    token: str
    access_token: str
    expires_in: int
    issued_at: str
