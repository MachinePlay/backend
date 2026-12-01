from fastapi import APIRouter, Request

from app.auth.dependencies import user_from_basic
from app.registry import service as registry
from app.registry.schemas import RegistryTokenOut

router = APIRouter(tags=["Auth & account"])


@router.get("/registry/token", response_model=RegistryTokenOut)
async def registry_token(request: Request) -> RegistryTokenOut:
    """Docker Registry v2 token endpoint; the ``mp_`` token is the Basic password."""
    user = await user_from_basic(request)
    return registry.issue_token(user, request.query_params.getlist("scope"))
