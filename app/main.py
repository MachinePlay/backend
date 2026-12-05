import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import APIRoute
from starlette.middleware.sessions import SessionMiddleware

from app import db, errors
from app.auth.router import router as auth_router
from app.books import service as books
from app.books.router import router as books_router
from app.config import settings
from app.engines.router import router as engines_router
from app.games.router import router as games_router
from app.play.router import router as play_router
from app.ratings import service as ratings
from app.ratings.router import router as ratings_router
from app.registry import service as registry
from app.registry.router import router as registry_router
from app.runners import connections
from app.runners.router import router as runners_router
from app.seo.router import router as seo_router
from app.streaming import lifecycle
from app.streaming.router import router as streaming_router
from app.tournaments import dispatch
from app.tournaments.router import router as tournaments_router
from app.users.router import router as users_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def register_hooks() -> None:
    lifecycle.on_game_finished(ratings.on_game_finished)
    lifecycle.on_game_finished(dispatch.on_game_finished)
    connections.on_runner_connected(dispatch.on_runner_connected)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    # A bad key should fail the deploy, not the first `docker push`. Dev runs an
    # open registry with no key.
    if settings.cookie_secure:
        registry.signer()
    register_hooks()
    client = await db.connect()
    await books.seed()
    await lifecycle.abort_orphan_games()
    # Also the backfill: games that ended while no backend was rating them.
    rated = await ratings.rate_unrated()
    if rated:
        logger.info("rated %d game(s) on startup", rated)
    try:
        yield
    finally:
        logger.info("lifespan shutdown")
        await client.close()


# Readable generated client names: `getGame`, not `get_game_game__game_id__get`.
def _operation_id(route: APIRoute) -> str:
    return route.name


API_DESCRIPTION = """
Backend for **[MachinePlay](https://machineplay.org)**.

Users upload UCI chess engines as Docker images; runners pull them from the
registry and play games via
[fastchess](https://github.com/Disservin/fastchess), streamed live to the
browser over Server-Sent Events.
"""

# Each `name` matches some route's `tags`.
TAGS_METADATA = [
    {
        "name": "Auth & account",
        "description": "GitHub OAuth login, the logged-in account, session and "
        "CLI tokens, and the Docker registry token endpoint.",
    },
    {
        "name": "Engines",
        "description": "The engine catalog: uploaded engines, their image "
        "versions, registration from the CLI, and deletion.",
    },
    {
        "name": "Profiles",
        "description": "Public user profiles.",
    },
    {
        "name": "Runners",
        "description": "The machines that play games: registered runners with "
        "their hardware and live online status.",
    },
    {
        "name": "Games",
        "description": "Start games and browse live or finished ones.",
    },
    {
        "name": "Tournaments",
        "description": "Round-robin and gauntlet tournaments: create one on a "
        "runner and watch its pairings play out with live standings.",
    },
    {
        "name": "Play",
        "description": "Unrated games of a person against their own engine, "
        "hosted on their machine by `machineplay play`.",
    },
    {
        "name": "Opening books",
        "description": "The opening lines games are dealt to start from, so "
        "two deterministic engines don't replay one game all tournament.",
    },
    {
        "name": "Admin",
        "description": "Maintenance endpoints for admins.",
    },
    {
        "name": "Live streaming",
        "description": "Server-Sent Events for live game updates and the runner "
        "WebSocket.",
    },
]

app = FastAPI(
    title="MachinePlay API",
    description=API_DESCRIPTION,
    version="0.1.0",
    openapi_tags=TAGS_METADATA,
    lifespan=lifespan,
    generate_unique_id_function=_operation_id,
    # Also drops FastAPI's `HTTPValidationError` from the schema.
    responses={"default": {"model": errors.ErrorOut, "description": "Error"}},
)

errors.install(app)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# `same_site="lax"` suffices: machineplay.org and api.machineplay.org share a
# registrable domain.
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    same_site="lax",
    https_only=settings.cookie_secure,
)

app.include_router(auth_router)
app.include_router(users_router)
app.include_router(registry_router)
app.include_router(engines_router)
app.include_router(games_router)
app.include_router(runners_router)
app.include_router(tournaments_router)
app.include_router(books_router)
app.include_router(ratings_router)
app.include_router(play_router)
app.include_router(streaming_router)
app.include_router(seo_router)
