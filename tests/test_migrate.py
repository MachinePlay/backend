from pathlib import Path

import pytest

from app import migrate
from app.games.models import Game

LOGS = """
async def migrate(database):
    await database["log"].insert_one({"name": __name__})
"""

FAILS = """
async def migrate(database):
    raise RuntimeError("boom")
"""


@pytest.fixture
def database() -> migrate.Database:
    return Game.get_pymongo_collection().database


async def logged(database: migrate.Database) -> list[str]:
    return [doc["name"] async for doc in database["log"].find().sort("_id")]


async def test_apply_runs_pending_in_order_once(
    database: migrate.Database, tmp_path: Path
) -> None:
    (tmp_path / "002_b.py").write_text(LOGS)
    (tmp_path / "001_a.py").write_text(LOGS)
    (tmp_path / "README.md").write_text("not a migration")

    assert await migrate.apply(database, tmp_path) == ["001_a", "002_b"]
    assert await migrate.apply(database, tmp_path) == []
    assert await logged(database) == ["001_a", "002_b"]
    assert await migrate.pending(database, tmp_path) == []


async def test_failed_migration_is_not_recorded_and_stops_the_run(
    database: migrate.Database, tmp_path: Path
) -> None:
    (tmp_path / "001_a.py").write_text(LOGS)
    (tmp_path / "002_b.py").write_text(FAILS)
    (tmp_path / "003_c.py").write_text(LOGS)

    with pytest.raises(RuntimeError, match="boom"):
        await migrate.apply(database, tmp_path)
    assert await logged(database) == ["001_a"]
    assert [p.stem for p in await migrate.pending(database, tmp_path)] == [
        "002_b",
        "003_c",
    ]
