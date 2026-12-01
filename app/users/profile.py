from app.documents import ref_field
from app.engines import queries as engine_queries
from app.engines.models import Engine
from app.games import queries as game_queries
from app.runners import service as runners
from app.runners.models import Runner
from app.tournaments.models import Tournament
from app.users.schemas import UserProfileOut
from app.users.service import by_login


async def profile(login: str) -> UserProfileOut:
    user = await by_login(login)
    owned = await Engine.find(ref_field(Engine.owner) == user.id).to_list()
    recent = await game_queries.recent_games([e.id for e in owned])
    return UserProfileOut(
        login=user.login,
        name=user.name,
        avatar_url=user.avatar_url,
        created_at=user.created_at,
        engines=await engine_queries.to_out(owned),
        games=await game_queries.to_out(recent),
        runners=await runners.to_out(
            await Runner.find(ref_field(Runner.owner) == user.id)
            .sort("+created_at")
            .to_list()
        ),
        tournament_count=await Tournament.find(
            ref_field(Tournament.creator) == user.id
        ).count(),
    )
