import asyncio
import json
from base64 import b64encode
from datetime import date, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response
from itsdangerous import TimestampSigner

from app.auth.tokens import mint_token
from app.config import settings
from app.documents import ref_field, utcnow
from app.engines import service as engines
from app.engines.models import Engine, EngineVersion
from app.fields import TimeControl
from app.games.models import Game, GameStatus
from app.main import app
from app.ratings.models import RatingChange
from app.users.models import User
from tests import factories


def _session_cookie(user: User) -> str:
    """Forge a logged-in session cookie the way SessionMiddleware signs it."""
    payload = b64encode(json.dumps({"user_id": str(user.id)}).encode("utf-8"))
    return TimestampSigner(settings.secret_key).sign(payload).decode("utf-8")


def _client(as_user: User | None = None) -> AsyncClient:
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    if as_user is not None:
        client.cookies.set("session", _session_cookie(as_user))
    return client


async def _engine_with_version(
    owner: User, name: str, digest: str = "sha256:aaa", repository: str | None = None
) -> Engine:
    engine = await Engine(name=name, owner=owner, owner_login=owner.login).insert()
    await EngineVersion(
        engine=engine,
        version="v1",
        image_repository=repository or f"{owner.login}/{name}",
        image_digest=digest,
        options=[],
    ).insert()
    return engine


def _game(white: Engine, black: Engine, status: GameStatus, **fields: Any) -> Game:
    return factories.game(white, black, status=status, **fields)


async def _only_version(engine: Engine) -> EngineVersion:
    version = await EngineVersion.find_one(ref_field(EngineVersion.engine) == engine.id)
    assert version is not None
    return version


async def test_list_engines_empty() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/engine")
    assert response.status_code == 200
    assert response.json() == []


async def test_list_engines_returns_inserted() -> None:
    owner = await User(github_id=100, login="alice").insert()
    await Engine(
        name="stockfish", description="sf", owner=owner, owner_login="alice"
    ).insert()
    await Engine(name="lc0", owner=owner, owner_login="alice").insert()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/engine")

    assert response.status_code == 200
    body = response.json()
    assert {e["name"] for e in body} == {"stockfish", "lc0"}
    sf = next(e for e in body if e["name"] == "stockfish")
    assert sf["description"] == "sf"


async def test_edit_engine_owner() -> None:
    alice = await User(github_id=1, login="alice").insert()
    engine = await _engine_with_version(alice, "sf")

    async with _client(as_user=alice) as client:
        resp = await client.patch(
            "/user/alice/sf",
            json={
                "name": "Stockfish",
                "description": "  the strong one  ",
                "tags": ["C++", "nnue", "c++", " ", "alpha-beta"],
            },
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "stockfish"
    assert body["description"] == "the strong one"
    # Lowercased, de-duplicated, blanks dropped, order preserved.
    assert body["tags"] == ["c++", "nnue", "alpha-beta"]
    # The engine moved to its new URL; its versions came along.
    reloaded = await Engine.get(engine.id)
    assert reloaded is not None and reloaded.name == "stockfish"
    assert len(body["versions"]) == 1


async def test_edit_engine_leaves_omitted_fields_alone() -> None:
    alice = await User(github_id=1, login="alice").insert()
    await Engine(
        name="sf",
        description="keep me",
        tags=["python"],
        owner=alice,
        owner_login="alice",
    ).insert()

    async with _client(as_user=alice) as client:
        resp = await client.patch("/user/alice/sf", json={"name": "sf2"})

    assert resp.status_code == 200
    assert resp.json()["description"] == "keep me"
    assert resp.json()["tags"] == ["python"]


async def test_edit_engine_credits() -> None:
    alice = await User(github_id=1, login="alice").insert()
    await _engine_with_version(alice, "sf")
    credits = {
        "author": " The Stockfish developers ",
        "source_url": "https://github.com/official-stockfish/Stockfish",
        "license": "GPL-3.0",
    }

    async with _client(as_user=alice) as client:
        set_ = await client.patch("/user/alice/sf", json=credits)
        bad = await client.patch("/user/alice/sf", json={"source_url": "github.com"})
        cleared = await client.patch("/user/alice/sf", json={"license": ""})

    assert set_.status_code == 200
    assert {k: set_.json()[k] for k in credits} == {
        **credits,
        "author": "The Stockfish developers",
    }
    assert bad.status_code == 422
    assert cleared.json()["license"] == ""
    assert cleared.json()["author"] == "The Stockfish developers"


async def test_edit_engine_rejects_bad_name_tags_and_clashes() -> None:
    alice = await User(github_id=1, login="alice").insert()
    await _engine_with_version(alice, "sf")
    await _engine_with_version(alice, "lc0")

    async with _client(as_user=alice) as client:
        # Not a slug, an existing name in the same namespace, a bad tag, and
        # more tags than the cap.
        assert (
            await client.patch("/user/alice/sf", json={"name": "Not A Slug"})
        ).status_code == 422
        assert (
            await client.patch("/user/alice/sf", json={"name": "lc0"})
        ).status_code == 409
        assert (
            await client.patch("/user/alice/sf", json={"tags": ["not a tag"]})
        ).status_code == 422
        assert (
            await client.patch(
                "/user/alice/sf", json={"tags": [f"t{i}" for i in range(11)]}
            )
        ).status_code == 422

    assert (await Engine.find_one(Engine.name == "sf")) is not None


async def test_edit_engine_requires_owner_or_admin() -> None:
    alice = await User(github_id=1, login="alice").insert()
    bob = await User(github_id=2, login="bob").insert()
    admin = await User(github_id=3, login="root", is_admin=True).insert()
    await _engine_with_version(alice, "sf")

    async with _client() as client:
        assert (
            await client.patch("/user/alice/sf", json={"description": "x"})
        ).status_code == 401
    async with _client(as_user=bob) as client:
        assert (
            await client.patch("/user/alice/sf", json={"description": "x"})
        ).status_code == 403
    async with _client(as_user=admin) as client:
        assert (
            await client.patch("/user/alice/sf", json={"description": "x"})
        ).status_code == 200


async def test_edit_engine_rename_frees_the_old_name() -> None:
    """A rename doesn't squat its old name: re-uploading under it creates a
    fresh engine rather than colliding on the (owner, name) unique index."""
    alice = await User(github_id=1, login="alice").insert()
    original = await _engine_with_version(alice, "sf")

    async with _client(as_user=alice) as client:
        assert (
            await client.patch("/user/alice/sf", json={"name": "sf-old"})
        ).status_code == 200

    revived = await Engine(name="sf", owner=alice, owner_login="alice").insert()
    assert revived.id != original.id
    assert await Engine.find(ref_field(Engine.owner) == alice.id).count() == 2


async def test_delete_engine_owner(manifest_deletes: list[tuple[str, str]]) -> None:
    alice = await User(github_id=1, login="alice").insert()
    engine = await _engine_with_version(alice, "sf", digest="sha256:aaa")
    other = await _engine_with_version(alice, "lc0", digest="sha256:bbb")
    # A finished game survives the delete: it renders from denormalized names.
    game = await _game(engine, other, GameStatus.ENDED).insert()

    async with _client(as_user=alice) as client:
        resp = await client.delete("/user/alice/sf")

    assert resp.status_code == 204
    assert await Engine.get(engine.id) is None
    assert (
        await EngineVersion.find(ref_field(EngineVersion.engine) == engine.id).count()
        == 0
    )
    assert await Game.get(game.id) is not None
    assert manifest_deletes == [("alice/sf", "sha256:aaa")]


async def test_delete_engine_requires_owner_or_admin(
    manifest_deletes: list[tuple[str, str]],
) -> None:
    alice = await User(github_id=1, login="alice").insert()
    bob = await User(github_id=2, login="bob").insert()
    admin = await User(github_id=3, login="root", is_admin=True).insert()
    await _engine_with_version(alice, "sf")

    async with _client() as client:
        assert (await client.delete("/user/alice/sf")).status_code == 401
    async with _client(as_user=bob) as client:
        assert (await client.delete("/user/alice/sf")).status_code == 403
    async with _client(as_user=admin) as client:
        assert (await client.delete("/user/alice/sf")).status_code == 204
    assert await Engine.find_all().count() == 0


async def test_delete_engine_blocked_while_games_active(
    manifest_deletes: list[tuple[str, str]],
) -> None:
    alice = await User(github_id=1, login="alice").insert()
    engine = await _engine_with_version(alice, "sf")
    other = await _engine_with_version(alice, "lc0")
    await _game(other, engine, GameStatus.PLAYING).insert()

    async with _client(as_user=alice) as client:
        resp = await client.delete("/user/alice/sf")

    assert resp.status_code == 409
    assert await Engine.get(engine.id) is not None
    assert manifest_deletes == []


async def test_delete_engine_keeps_manifests_other_versions_still_reference(
    manifest_deletes: list[tuple[str, str]],
) -> None:
    alice = await User(github_id=1, login="alice").insert()
    # Both engines' versions point at the same image; only the digest unique to
    # the deleted engine may be removed from the registry.
    await _engine_with_version(
        alice, "sf", digest="sha256:shared", repository="alice/sf"
    )
    keeper = await Engine(name="sf2", owner=alice, owner_login="alice").insert()
    await EngineVersion(
        engine=keeper,
        version="v1",
        image_repository="alice/sf",
        image_digest="sha256:shared",
        options=[],
    ).insert()
    await EngineVersion(
        engine=(await Engine.find_one(Engine.name == "sf")),
        version="v2",
        image_repository="alice/sf",
        image_digest="sha256:unique",
        options=[],
    ).insert()

    async with _client(as_user=alice) as client:
        resp = await client.delete("/user/alice/sf")

    assert resp.status_code == 204
    assert manifest_deletes == [("alice/sf", "sha256:unique")]


@pytest.fixture
def image_copies(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    calls: list[tuple[str, str, str]] = []

    async def fake(source: str, target: str, digest: str) -> None:
        calls.append((source, target, digest))

    monkeypatch.setattr(settings, "registry_api_url", "http://registry")
    monkeypatch.setattr("app.registry.service.copy_image", fake)
    return calls


async def test_transfer_engine_moves_versions_images_and_games(
    image_copies: list[tuple[str, str, str]],
    manifest_deletes: list[tuple[str, str]],
) -> None:
    alice = await User(github_id=1, login="alice").insert()
    await User(github_id=2, login="bob").insert()
    # A renamed engine's older versions sit in the repository of its old name.
    engine = await _engine_with_version(alice, "sf", repository="alice/oldsf")
    await EngineVersion(
        engine=engine,
        version="v2",
        image_repository="alice/sf",
        image_digest="sha256:bbb",
        options=[],
    ).insert()
    other = await _engine_with_version(alice, "lc0")
    game = await _game(engine, other, GameStatus.ENDED).insert()

    async with _client(as_user=alice) as client:
        resp = await client.post("/user/alice/sf/transfer", json={"new_owner": "Bob"})
        assert resp.status_code == 200
        assert resp.json()["owner_login"] == "bob"
        assert (await client.get("/user/alice/sf")).status_code == 404
        assert len((await client.get("/user/bob/sf")).json()["games"]) == 1

    assert sorted(image_copies) == [
        ("alice/oldsf", "bob/sf", "sha256:aaa"),
        ("alice/sf", "bob/sf", "sha256:bbb"),
    ]
    versions = await EngineVersion.find(
        ref_field(EngineVersion.engine) == engine.id
    ).to_list()
    assert {(v.image_repository, v.image_digest) for v in versions} == {
        ("bob/sf", "sha256:aaa"),
        ("bob/sf", "sha256:bbb"),
    }
    assert sorted(manifest_deletes) == [
        ("alice/oldsf", "sha256:aaa"),
        ("alice/sf", "sha256:bbb"),
    ]
    assert await Game.get(game.id) is not None


async def test_transfer_engine_requires_owner_or_admin(
    image_copies: list[tuple[str, str, str]],
    manifest_deletes: list[tuple[str, str]],
) -> None:
    alice = await User(github_id=1, login="alice").insert()
    bob = await User(github_id=2, login="bob").insert()
    admin = await User(github_id=3, login="root", is_admin=True).insert()
    await _engine_with_version(alice, "sf")
    body = {"new_owner": "bob"}

    async with _client() as client:
        assert (
            await client.post("/user/alice/sf/transfer", json=body)
        ).status_code == 401
    async with _client(as_user=bob) as client:
        assert (
            await client.post("/user/alice/sf/transfer", json=body)
        ).status_code == 403
    async with _client(as_user=admin) as client:
        assert (
            await client.post("/user/alice/sf/transfer", json=body)
        ).status_code == 200
    assert image_copies == [("alice/sf", "bob/sf", "sha256:aaa")]


@pytest.mark.parametrize(
    ("new_owner", "status"),
    [("nobody", 422), ("alice", 422), ("bob", 409)],
)
async def test_transfer_engine_refused(
    image_copies: list[tuple[str, str, str]],
    manifest_deletes: list[tuple[str, str]],
    new_owner: str,
    status: int,
) -> None:
    alice = await User(github_id=1, login="alice").insert()
    bob = await User(github_id=2, login="bob").insert()
    engine = await _engine_with_version(alice, "sf")
    await _engine_with_version(bob, "sf")

    async with _client(as_user=alice) as client:
        resp = await client.post(
            "/user/alice/sf/transfer", json={"new_owner": new_owner}
        )

    assert resp.status_code == status
    assert (await _only_version(engine)).image_repository == "alice/sf"
    assert not image_copies and not manifest_deletes


async def test_transfer_engine_blocked_while_games_active(
    image_copies: list[tuple[str, str, str]],
    manifest_deletes: list[tuple[str, str]],
) -> None:
    alice = await User(github_id=1, login="alice").insert()
    await User(github_id=2, login="bob").insert()
    engine = await _engine_with_version(alice, "sf")
    other = await _engine_with_version(alice, "lc0")
    await _game(other, engine, GameStatus.PENDING).insert()

    async with _client(as_user=alice) as client:
        resp = await client.post("/user/alice/sf/transfer", json={"new_owner": "bob"})

    assert resp.status_code == 409
    assert await Engine.find_one(Engine.owner_login == "alice", Engine.name == "sf")
    assert not image_copies and not manifest_deletes


async def test_transfer_engine_keeps_its_images_if_a_copy_fails(
    monkeypatch: pytest.MonkeyPatch,
    manifest_deletes: list[tuple[str, str]],
) -> None:
    async def failing(source: str, target: str, digest: str) -> None:
        raise RuntimeError("registry down")

    monkeypatch.setattr(settings, "registry_api_url", "http://registry")
    monkeypatch.setattr("app.registry.service.copy_image", failing)
    alice = await User(github_id=1, login="alice").insert()
    await User(github_id=2, login="bob").insert()
    engine = await _engine_with_version(alice, "sf")

    with pytest.raises(RuntimeError):
        await engines.transfer_engine(alice, engine, "bob")

    assert await Engine.find_one(Engine.owner_login == "alice", Engine.name == "sf")
    assert (await _only_version(engine)).image_repository == "alice/sf"
    assert manifest_deletes == []


async def test_rename_version_owner() -> None:
    """A rename moves the label only: the image stays pinned where it was
    pushed, and a game that already played keeps the string it recorded."""
    alice = await User(github_id=1, login="alice").insert()
    engine = await _engine_with_version(alice, "sf")
    other = await _engine_with_version(alice, "lc0")
    version = await _only_version(engine)
    played = await _game(
        engine, other, GameStatus.ENDED, white_version=version
    ).insert()

    async with _client(as_user=alice) as client:
        resp = await client.patch(
            f"/user/alice/sf/version/{version.id}", json={"version": "  v1.1  "}
        )

    assert resp.status_code == 200
    assert [v["version"] for v in resp.json()["versions"]] == ["v1.1"]
    reloaded = await EngineVersion.get(version.id)
    assert reloaded is not None
    assert reloaded.version == "v1.1"
    assert (reloaded.image_repository, reloaded.image_digest) == (
        "alice/sf",
        "sha256:aaa",
    )
    history = await Game.get(played.id)
    assert history is not None and history.white_version_name == "v1"


async def test_rename_version_rejects_bad_labels_and_clashes() -> None:
    alice = await User(github_id=1, login="alice").insert()
    engine = await _engine_with_version(alice, "sf")
    v1 = await _only_version(engine)
    await EngineVersion(
        engine=engine,
        version="v2",
        image_repository="alice/sf",
        image_digest="sha256:bbb",
        options=[],
    ).insert()
    foreign = await _only_version(await _engine_with_version(alice, "lc0"))

    async with _client(as_user=alice) as client:

        async def rename(version_id: UUID, label: str) -> int:
            resp = await client.patch(
                f"/user/alice/sf/version/{version_id}", json={"version": label}
            )
            return resp.status_code

        # Not tag-shaped (leading separator, a space), and a label this engine's
        # other version already uses.
        assert await rename(v1.id, "-nope") == 422
        assert await rename(v1.id, "v 1") == 422
        assert await rename(v1.id, "v2") == 409
        assert await rename(v1.id, "x" * 65) == 422
        # A version of a different engine, and one that exists nowhere: the URL
        # names a pair that doesn't go together either way.
        assert await rename(foreign.id, "v9") == 404
        assert await rename(uuid4(), "v9") == 404

    unchanged = await EngineVersion.get(v1.id)
    assert unchanged is not None and unchanged.version == "v1"


async def _upload(user: User, version: str, **extra: Any) -> Response:
    token = await mint_token(user)
    async with _client() as client:
        return await client.post(
            "/engine/register",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "name": "sf",
                "version": version,
                "repository": f"{user.login}/sf",
                "digest": "sha256:" + "a" * 64,
                "options": [],
                "size_bytes": 1,
                **extra,
            },
        )


async def test_concurrent_uploads_of_one_version_conflict() -> None:
    alice = await User(github_id=1, login="alice").insert()

    responses = await asyncio.gather(_upload(alice, "v1"), _upload(alice, "v1"))

    assert sorted(r.status_code for r in responses) == [200, 409]
    [loser] = [r for r in responses if r.status_code == 409]
    assert (
        loser.json()["error"]["message"] == "version 'v1' already exists for alice/sf"
    )


async def test_concurrent_first_uploads_share_the_engine() -> None:
    alice = await User(github_id=1, login="alice").insert()

    responses = await asyncio.gather(_upload(alice, "v1"), _upload(alice, "v2"))

    assert [r.status_code for r in responses] == [200, 200]
    assert await Engine.count() == 1
    assert await EngineVersion.count() == 2


async def test_concurrent_renames_to_one_name_conflict() -> None:
    alice = await User(github_id=1, login="alice").insert()
    await _engine_with_version(alice, "sf")
    await _engine_with_version(alice, "lc0")

    async with _client(as_user=alice) as client:
        responses = await asyncio.gather(
            client.patch("/user/alice/sf", json={"name": "new"}),
            client.patch("/user/alice/lc0", json={"name": "new"}),
        )

    assert sorted(r.status_code for r in responses) == [200, 409]
    [loser] = [r for r in responses if r.status_code == 409]
    assert loser.json()["error"]["message"] == "alice/new already exists"


async def test_concurrent_version_renames_to_one_label_conflict() -> None:
    alice = await User(github_id=1, login="alice").insert()
    engine = await _engine_with_version(alice, "sf")
    v1 = await _only_version(engine)
    v2 = await EngineVersion(
        engine=engine,
        version="v2",
        image_repository="alice/sf",
        image_digest="sha256:bbb",
        options=[],
    ).insert()

    async with _client(as_user=alice) as client:
        responses = await asyncio.gather(
            *(
                client.patch(f"/user/alice/sf/version/{v.id}", json={"version": "v3"})
                for v in (v1, v2)
            )
        )

    assert sorted(r.status_code for r in responses) == [200, 409]
    [loser] = [r for r in responses if r.status_code == 409]
    assert (
        loser.json()["error"]["message"] == "version 'v3' already exists for alice/sf"
    )


async def test_rename_version_requires_owner_or_admin() -> None:
    alice = await User(github_id=1, login="alice").insert()
    bob = await User(github_id=2, login="bob").insert()
    admin = await User(github_id=3, login="root", is_admin=True).insert()
    version = await _only_version(await _engine_with_version(alice, "sf"))
    path = f"/user/alice/sf/version/{version.id}"

    async with _client() as client:
        assert (await client.patch(path, json={"version": "v2"})).status_code == 401
    async with _client(as_user=bob) as client:
        assert (await client.patch(path, json={"version": "v2"})).status_code == 403
    async with _client(as_user=admin) as client:
        assert (await client.patch(path, json={"version": "v2"})).status_code == 200


async def test_delete_version_owner(manifest_deletes: list[tuple[str, str]]) -> None:
    """One version goes; the engine, its other versions and finished games stay."""
    alice = await User(github_id=1, login="alice").insert()
    engine = await _engine_with_version(alice, "sf", digest="sha256:aaa")
    other = await _engine_with_version(alice, "lc0")
    old = await _only_version(engine)
    new = await EngineVersion(
        engine=engine,
        version="v2",
        image_repository="alice/sf",
        image_digest="sha256:bbb",
        options=[],
    ).insert()
    played = await _game(engine, other, GameStatus.ENDED, white_version=old).insert()

    async with _client(as_user=alice) as client:
        resp = await client.delete(f"/user/alice/sf/version/{old.id}")

    assert resp.status_code == 204
    assert await EngineVersion.get(old.id) is None
    assert await EngineVersion.get(new.id) is not None
    assert await Engine.get(engine.id) is not None
    # The finished game renders from its denormalized names/version strings.
    history = await Game.get(played.id)
    assert history is not None and history.white_version_name == "v1"
    assert manifest_deletes == [("alice/sf", "sha256:aaa")]


async def test_delete_version_requires_owner_or_admin(
    manifest_deletes: list[tuple[str, str]],
) -> None:
    alice = await User(github_id=1, login="alice").insert()
    bob = await User(github_id=2, login="bob").insert()
    admin = await User(github_id=3, login="root", is_admin=True).insert()
    version = await _only_version(await _engine_with_version(alice, "sf"))
    path = f"/user/alice/sf/version/{version.id}"

    async with _client() as client:
        assert (await client.delete(path)).status_code == 401
    async with _client(as_user=bob) as client:
        assert (await client.delete(path)).status_code == 403
    assert manifest_deletes == []
    async with _client(as_user=admin) as client:
        assert (await client.delete(path)).status_code == 204
    assert await EngineVersion.get(version.id) is None


async def test_delete_version_blocked_while_its_own_games_are_active(
    manifest_deletes: list[tuple[str, str]],
) -> None:
    """Only games of *that* version block it — a tournament's un-played pairings
    are PENDING games, so an entered version can't vanish mid-tournament."""
    alice = await User(github_id=1, login="alice").insert()
    engine = await _engine_with_version(alice, "sf")
    other = await _engine_with_version(alice, "lc0")
    entered = await _only_version(engine)
    idle = await EngineVersion(
        engine=engine,
        version="v2",
        image_repository="alice/sf",
        image_digest="sha256:bbb",
        options=[],
    ).insert()
    await _game(other, engine, GameStatus.PENDING, black_version=entered).insert()

    async with _client(as_user=alice) as client:
        blocked = await client.delete(f"/user/alice/sf/version/{entered.id}")
        allowed = await client.delete(f"/user/alice/sf/version/{idle.id}")

    assert blocked.status_code == 409
    assert await EngineVersion.get(entered.id) is not None
    assert allowed.status_code == 204
    assert manifest_deletes == [("alice/sf", "sha256:bbb")]


async def test_delete_version_keeps_manifest_another_version_still_references(
    manifest_deletes: list[tuple[str, str]],
) -> None:
    alice = await User(github_id=1, login="alice").insert()
    engine = await _engine_with_version(alice, "sf", digest="sha256:shared")
    duplicate = await EngineVersion(
        engine=engine,
        version="v2",
        image_repository="alice/sf",
        image_digest="sha256:shared",
        options=[],
    ).insert()

    async with _client(as_user=alice) as client:
        resp = await client.delete(f"/user/alice/sf/version/{duplicate.id}")

    assert resp.status_code == 204
    assert manifest_deletes == []


async def test_delete_last_version_leaves_an_empty_engine(
    manifest_deletes: list[tuple[str, str]],
) -> None:
    """Deleting everything playable keeps the engine (and its description, tags
    and URL) around, listed with no versions."""
    alice = await User(github_id=1, login="alice").insert()
    engine = await _engine_with_version(alice, "sf")
    version = await _only_version(engine)

    async with _client(as_user=alice) as client:
        assert (
            await client.delete(f"/user/alice/sf/version/{version.id}")
        ).status_code == 204
        listed = await client.get("/engine")
        detail = await client.get("/user/alice/sf")

    assert await Engine.get(engine.id) is not None
    assert [e["version_count"] for e in listed.json()] == [0]
    assert detail.json()["versions"] == []


async def test_register_version_rejects_a_label_that_is_not_tag_shaped() -> None:
    """The version doubles as the pushed image's docker tag; the CLI checks the
    same shape before pushing, so this is the backstop."""
    alice = await User(github_id=1, login="alice").insert()
    headers = {"Authorization": f"Bearer {await mint_token(alice)}"}
    body = {
        "name": "sf",
        "version": "release 1",
        "repository": "alice/sf",
        "digest": "sha256:" + "a" * 64,
        "options": [],
    }

    async with _client() as client:
        rejected = await client.post("/engine/register", json=body, headers=headers)
        accepted = await client.post(
            "/engine/register", json={**body, "version": "release-1"}, headers=headers
        )

    assert rejected.status_code == 422
    assert accepted.status_code == 200


async def test_engine_stats_count_finished_games_from_both_sides() -> None:
    alice = await User(github_id=1, login="alice").insert()
    a = await _engine_with_version(alice, "a")
    b = await _engine_with_version(alice, "b", digest="sha256:bbb")
    va = await _only_version(a)

    def finished(white: Engine, black: Engine, result: str) -> Game:
        g = _game(white, black, GameStatus.ENDED)
        g.result = result
        g.ended_at = utcnow()
        return g

    won = finished(a, b, "1-0")
    won.rated, won.rated_at, won.tc = True, utcnow(), TimeControl("180+2")
    won.white_version = EngineVersion.link_from_id(va.id)
    won.white_rating = RatingChange(before=1500, after=1520)
    old = finished(b, a, "0-1")
    old.rated, old.rated_at, old.tc = True, utcnow(), TimeControl("180+2")
    old.black_version = EngineVersion.link_from_id(va.id)
    old.black_rating = RatingChange(before=1480, after=1500)
    old.ended_at = utcnow() - timedelta(days=8)
    await won.insert()
    await old.insert()
    await finished(b, a, "1/2-1/2").insert()
    await finished(a, b, "0-1").insert()
    await _game(a, b, GameStatus.PLAYING).insert()
    await _game(a, b, GameStatus.ABORTED).insert()

    async with _client() as client:
        body = (await client.get("/engine")).json()
        detail = (await client.get("/user/alice/a")).json()

    stats = next(e for e in body if e["name"] == "a")
    assert (stats["wins"], stats["draws"], stats["losses"]) == (2, 1, 1)
    assert stats["games_played"] == 4
    assert stats["last_game_at"] is not None
    # Only the rated game inside the last week moves the weekly delta.
    assert stats["week_delta"] == {"blitz": 20.0}
    assert detail["games_played"] == 4
    assert len(detail["versions"]) == 1


async def test_week_delta_sums_the_latest_versions_changes_per_category() -> None:
    alice = await User(github_id=1, login="alice").insert()
    a = await _engine_with_version(alice, "a")
    b = await _engine_with_version(alice, "b", digest="sha256:bbb")
    va, vb = await _only_version(a), await _only_version(b)
    old_va = uuid4()

    async def rated(
        white: UUID, black: UUID, tc: str, white_delta: float, black_delta: float
    ) -> None:
        g = _game(a, b, GameStatus.ENDED)
        g.rated, g.rated_at, g.ended_at = True, utcnow(), utcnow()
        g.tc = TimeControl(tc)
        g.white_version = EngineVersion.link_from_id(white)
        g.black_version = EngineVersion.link_from_id(black)
        g.white_rating = RatingChange(before=1500, after=1500 + white_delta)
        g.black_rating = RatingChange(before=1500, after=1500 + black_delta)
        await g.insert()

    await rated(va.id, vb.id, "180+2", 20, -10)
    await rated(vb.id, va.id, "300+3", 4, -8)
    await rated(vb.id, va.id, "30+0.3", -3, 3)
    await rated(old_va, vb.id, "180+2", 100, -1)
    await rated(old_va, uuid4(), "180+2", 100, 100)
    # Rated with no change, as when the opponent's version was deleted.
    unchanged = _game(a, b, GameStatus.ENDED, tc="900+10")
    unchanged.rated, unchanged.rated_at, unchanged.ended_at = True, utcnow(), utcnow()
    unchanged.white_version = EngineVersion.link_from_id(va.id)
    await unchanged.insert()

    async with _client() as client:
        body = (await client.get("/engine")).json()
        detail = (await client.get("/user/alice/a")).json()

    deltas = {e["name"]: e["week_delta"] for e in body}
    assert deltas == {
        "a": {"blitz": 12.0, "bullet": 3.0},
        "b": {"blitz": -7.0, "bullet": -3.0},
    }
    assert detail["week_delta"] == deltas["a"]


async def test_register_version_records_its_registry_blobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_blobs(repository: str, digest: str) -> dict[str, int]:
        assert repository == "alice/sf"
        return {"sha256:base": 100, "sha256:top": 5}

    monkeypatch.setattr(settings, "registry_api_url", "http://registry")
    monkeypatch.setattr("app.registry.service.image_blobs", fake_blobs)
    alice = await User(github_id=1, login="alice").insert()

    assert (await _upload(alice, "v1")).status_code == 200

    [version] = await EngineVersion.find_all().to_list()
    assert version.blobs == {"sha256:base": 100, "sha256:top": 5}


async def test_engine_detail_sizes_versions_by_the_blobs_they_add() -> None:
    alice = await User(github_id=1, login="alice").insert()
    engine = await Engine(name="sf", owner=alice, owner_login="alice").insert()
    start = utcnow()
    for i, blobs in enumerate([{"base": 100, "v1": 10}, {"base": 100, "v2": 20}, {}]):
        await EngineVersion(
            engine=engine,
            version=f"v{i + 1}",
            image_repository="alice/sf",
            image_digest=f"sha256:{i}",
            options=[],
            blobs=blobs,
            created_at=start + timedelta(minutes=i),
        ).insert()

    async with _client() as client:
        body = (await client.get("/user/alice/sf")).json()

    sizes = {
        v["version"]: (v["download_bytes"], v["new_bytes"]) for v in body["versions"]
    }
    assert sizes == {"v1": (110, 110), "v2": (120, 20), "v3": (None, None)}
    assert body["stored_bytes"] == 130


async def test_versions_order_by_release_date() -> None:
    """A backport uploaded last but released earlier is neither listed first
    nor what an engine plays by default."""
    alice = await User(github_id=1, login="alice").insert()
    engine = await Engine(name="sf", owner=alice, owner_login="alice").insert()
    start = utcnow()
    for i, (label, released) in enumerate(
        [("v2", date(2024, 5, 1)), ("v1-backport", date(2023, 1, 1))]
    ):
        await EngineVersion(
            engine=engine,
            version=label,
            image_repository="alice/sf",
            image_digest=f"sha256:{i}",
            options=[],
            blobs={"base": 100, label: 10},
            released_on=released,
            created_at=start + timedelta(minutes=i),
        ).insert()

    async with _client() as client:
        body = (await client.get("/user/alice/sf")).json()

    assert [
        (v["version"], v["released_on"], v["new_bytes"]) for v in body["versions"]
    ] == [
        ("v2", "2024-05-01", 110),
        ("v1-backport", "2023-01-01", 10),
    ]
    assert (await engines.resolve_version(engine, None)).version == "v2"


async def test_register_version_with_its_release_date() -> None:
    alice = await User(github_id=1, login="alice").insert()
    tomorrow_plus = (utcnow() + timedelta(days=2)).date().isoformat()

    assert (await _upload(alice, "8", released_on="2016-11-01")).status_code == 200
    future = await _upload(alice, "9", released_on=tomorrow_plus)

    assert future.status_code == 422
    [version] = await EngineVersion.find_all().to_list()
    assert (version.version, version.released_on) == ("8", date(2016, 11, 1))


async def test_register_version_records_its_declared_options() -> None:
    alice = await User(github_id=1, login="alice").insert()
    hash_option = {"name": "Hash", "type": "spin", "default": "16", "min": 1, "max": 64}

    assert (await _upload(alice, "1", options=[hash_option])).status_code == 200
    missing = await _upload(alice, "2", options=None)

    assert missing.status_code == 422
    async with _client() as client:
        detail = (await client.get("/user/alice/sf")).json()
    assert detail["versions"][0]["options"] == [hash_option | {"vars": []}]


async def test_edit_version_release_date() -> None:
    alice = await User(github_id=1, login="alice").insert()
    engine = await _engine_with_version(alice, "sf")
    version = await _only_version(engine)
    assert version.released_on == utcnow().date()
    url = f"/user/alice/sf/version/{version.id}"
    tomorrow_plus = (utcnow() + timedelta(days=2)).date().isoformat()

    async with _client(as_user=alice) as client:
        resp = await client.patch(url, json={"released_on": "2016-11-01"})
        future = await client.patch(url, json={"released_on": tomorrow_plus})

    assert resp.status_code == 200
    assert resp.json()["versions"][0]["released_on"] == "2016-11-01"
    assert future.status_code == 422
    reloaded = await EngineVersion.get(version.id)
    assert reloaded is not None
    assert (reloaded.version, reloaded.released_on) == ("v1", date(2016, 11, 1))
