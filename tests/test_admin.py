from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.admin import host
from app.auth.tokens import mint_token
from app.config import settings
from app.engines.models import Engine, EngineVersion
from app.main import app
from app.users.models import User
from tests import factories


@pytest.fixture(autouse=True)
async def isolated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[None]:
    monkeypatch.setattr(settings, "docker_socket", str(tmp_path / "no.sock"))
    monkeypatch.setattr(settings, "admin_disk_paths", [tmp_path, tmp_path / "gone"])
    yield
    if host._measuring is not None:
        await host._measuring
    host._sizes.clear()
    host._measured_at = None


async def _engine(owner: User, name: str, *versions: dict[str, int]) -> Engine:
    engine = await Engine(name=name, owner=owner, owner_login=owner.login).insert()
    for i, blobs in enumerate(versions):
        await EngineVersion(
            engine=engine,
            version=f"v{i}",
            image_repository=f"{owner.login}/{name}",
            image_digest=f"sha256:{name}{i}",
            options=[],
            blobs=blobs,
        ).insert()
    return engine


async def _get(user: User) -> httpx.Response:
    headers = {"Authorization": f"Bearer {await mint_token(user)}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.get("/admin/resources", headers=headers)


async def test_admin_only() -> None:
    alice = await User(github_id=1, login="alice").insert()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/admin/resources")).status_code == 401
    assert (await _get(alice)).status_code == 403


async def test_usage_by_user() -> None:
    admin = await User(github_id=1, login="alice", is_admin=True).insert()
    bob = await User(github_id=2, login="bob").insert()
    a = await _engine(admin, "a", {"base": 100, "a1": 10}, {"base": 100, "a2": 20})
    await _engine(bob, "b", {"base": 100, "b1": 5}, {})
    await factories.game(a).insert()
    await factories.game(a).insert()

    resp = await _get(admin)

    assert resp.status_code == 200
    body = resp.json()
    assert [u["login"] for u in body["users"]] == ["alice", "bob"]
    alice_row, bob_row = body["users"]
    assert alice_row["engines"] == 1 and alice_row["versions"] == 2
    assert alice_row["games"] == 2 and alice_row["game_bytes"] > 0
    # The shared base layer counts for each user but is nobody's alone.
    assert alice_row["registry_bytes"] == 130
    assert alice_row["registry_exclusive_bytes"] == 30
    assert bob_row["registry_bytes"] == 105
    assert bob_row["registry_exclusive_bytes"] == 5
    assert body["registry"] == {
        "referenced_bytes": 135,
        "versions": 4,
        "unsized_versions": 1,
    }
    assert [
        (e["name"], e["registry_bytes"], e["unsized_versions"]) for e in body["engines"]
    ] == [
        ("a", 130, 0),
        ("b", 105, 1),
    ]
    assert body["docker"] is None
    assert {c["name"] for c in body["mongo"]["collections"]} >= {"Game", "User"}


async def test_users_newest_first() -> None:
    admin = await User(
        github_id=1, github_login="Alice", login="alice", is_admin=True
    ).insert()
    await User(github_id=2, github_login="bobby", login="bob").insert()
    headers = {"Authorization": f"Bearer {await mint_token(admin)}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/admin/users", headers=headers)
    assert resp.status_code == 200
    assert [(u["login"], u["github_login"]) for u in resp.json()] == [
        ("bob", "bobby"),
        ("alice", "Alice"),
    ]


async def test_disk_usage_waits_to_be_asked() -> None:
    assert not host.disk_usage().measuring
    assert host._measuring is None


async def test_disk_usage_measures_existing_paths(tmp_path: Path) -> None:
    (tmp_path / "blob").write_bytes(b"x" * 100_000)

    host.measure()
    assert host.disk_usage().measuring
    assert host._measuring is not None
    await host._measuring

    usage = host.disk_usage()
    assert not usage.measuring and usage.measured_at is not None
    [entry] = usage.paths
    assert entry.path == str(tmp_path)
    assert entry.bytes is not None and entry.bytes >= 100_000


async def test_disk_usage_counts_hard_links_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "blob").write_bytes(b"x" * 100_000)
    (second / "blob").hardlink_to(first / "blob")
    monkeypatch.setattr(settings, "admin_disk_paths", [first, second])

    host.measure()
    assert host._measuring is not None
    await host._measuring

    sizes = {p.path: p.bytes or 0 for p in host.disk_usage().paths}
    assert sizes[str(first)] >= 100_000 > sizes[str(second)] > 0
