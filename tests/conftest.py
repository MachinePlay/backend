from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from pymongo import AsyncMongoClient
from testcontainers.mongodb import MongoDbContainer

from app import db, signals
from app.books import service as books
from app.config import settings
from app.ratings import service as ratings

TEST_DB = "machineplay_test"


@pytest.fixture(scope="session")
def mongo_container() -> Iterator[MongoDbContainer]:
    with MongoDbContainer("mongo:7") as container:
        yield container


@pytest.fixture(scope="session")
async def mongo_client(
    mongo_container: MongoDbContainer,
) -> AsyncIterator[AsyncMongoClient[dict[str, Any]]]:
    client = await db.connect(mongo_container.get_connection_url(), TEST_DB)
    try:
        yield client
    finally:
        await client.drop_database(TEST_DB)
        await client.close()


@pytest.fixture(autouse=True)
def no_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dev .env may point at a local registry; tests fake the one they need."""
    monkeypatch.setattr(settings, "registry_api_url", "")


@pytest.fixture(autouse=True)
async def clean_db(mongo_client: AsyncMongoClient[dict[str, Any]]) -> None:
    database = mongo_client[TEST_DB]
    for name in await database.list_collection_names():
        await database[name].delete_many({})
    # Books are shipped data; reseed them as startup does.
    await books.seed()


@pytest.fixture(autouse=True)
async def ratings_worker(clean_db: None) -> AsyncIterator[signals.Worker]:
    """Started as startup does; also stops the runner workers a test started."""
    worker = ratings.start_worker()
    try:
        yield worker
    finally:
        await signals.stop_all()


@pytest.fixture
def manifest_deletes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record registry manifest deletes instead of calling a real registry."""
    calls: list[tuple[str, str]] = []

    async def fake(repository: str, digest: str) -> None:
        calls.append((repository, digest))

    monkeypatch.setattr("app.registry.service.delete_manifest", fake)
    return calls
