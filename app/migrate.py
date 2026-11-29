"""Apply the scripts in ``migrations/`` that the ``migrations`` collection
hasn't recorded, in name order. See ``migrations/README.md``."""

import argparse
import asyncio
import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from pymongo.asynchronous.database import AsyncDatabase

from app import db
from app.config import settings

MIGRATIONS_DIR = Path(__file__).parent.parent / "migrations"
COLLECTION = "migrations"

Database = AsyncDatabase[dict[str, Any]]


async def pending(database: Database, directory: Path = MIGRATIONS_DIR) -> list[Path]:
    applied = set(await database[COLLECTION].distinct("_id"))
    scripts = sorted(directory.glob("[0-9][0-9][0-9]_*.py"))
    return [path for path in scripts if path.stem not in applied]


def _load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def apply(database: Database, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Run each pending migration and record it once it succeeds; stop at the
    first failure."""
    applied = []
    for path in await pending(database, directory):
        print(f"applying {path.stem}")
        await _load(path).migrate(database)
        await database[COLLECTION].insert_one(
            {"_id": path.stem, "applied_at": datetime.now(UTC)}
        )
        applied.append(path.stem)
    return applied


async def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.migrate")
    parser.add_argument(
        "--pending", action="store_true", help="list pending migrations and exit"
    )
    args = parser.parse_args()
    # Index builds wait for the app's startup, so a migration can first fix the
    # data a new unique index needs.
    client = await db.connect(indexes=False)
    try:
        database = client[settings.mongo_db]
        if args.pending:
            for path in await pending(database):
                print(path.stem)
            return
        applied = await apply(database)
        print(f"applied {len(applied)} migration(s)")
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
