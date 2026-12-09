"""Every error response has the same shape, whatever raised it."""

from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response

from app.auth.tokens import mint_token
from app.books import service as books
from app.config import settings
from app.engines.models import Engine, EngineVersion
from app.main import app
from app.runners.models import Runner
from app.users.models import User


def _client(headers: dict[str, str] | None = None) -> AsyncClient:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    return AsyncClient(transport=transport, base_url="http://test", headers=headers)


async def _user() -> tuple[User, dict[str, str]]:
    user = await User(github_id=1, login="alice").insert()
    return user, {"Authorization": f"Bearer {await mint_token(user)}"}


def _error(resp: Response, status: int, code: str) -> dict[str, Any]:
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert list(body) == ["error"]
    error: dict[str, Any] = body["error"]
    assert set(error) == {"code", "message", "details"}
    assert error["code"] == code
    return error


async def test_unknown_routes_and_methods() -> None:
    async with _client() as client:
        _error(await client.get("/no/such/route/here"), 404, "not_found")
        wrong_method = await client.put("/engine")
    _error(wrong_method, 405, "method_not_allowed")
    assert wrong_method.headers["allow"] == "GET"


async def test_malformed_path_id_is_not_found() -> None:
    async with _client() as client:
        _error(await client.get("/game/not-a-uuid"), 404, "not_found")


async def test_unhandled_exception_keeps_cors_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom() -> None:
        raise RuntimeError("secret internals")

    monkeypatch.setattr(books, "list_books", boom)
    origin = settings.cors_origins[0]
    async with _client({"Origin": origin}) as client:
        resp = await client.get("/book")
    assert "secret" not in _error(resp, 500, "internal_error")["message"]
    assert resp.headers["access-control-allow-origin"] == origin


async def test_invalid_fields_are_named_and_not_echoed() -> None:
    _, headers = await _user()
    body = {
        "name": "a b",
        "version": "v1",
        "repository": "alice/bot",
        "digest": "sha256:" + "a" * 64,
        "options": [],
        "size_bytes": -123456,
    }
    async with _client(headers) as client:
        resp = await client.post("/engine/register", json=body)
    error = _error(resp, 422, "invalid_request")
    assert set(error["details"]) == {"name", "size_bytes"}
    # Our validators speak for themselves; pydantic's need the field's name.
    assert error["message"].startswith("engine name must be")
    assert "size_bytes: Input should be" in error["message"]
    assert "123456" not in resp.text


async def test_malformed_json_and_query() -> None:
    _, headers = await _user()
    async with _client(headers) as client:
        bad_json = await client.post(
            "/game", content="{", headers={"Content-Type": "application/json"}
        )
        bad_query = await client.get("/game?limit=999")
    assert set(_error(bad_json, 422, "invalid_request")["details"]) == {"body"}
    assert set(_error(bad_query, 422, "invalid_request")["details"]) == {"limit"}


async def test_error_shape_is_the_documented_one() -> None:
    schema = app.openapi()
    assert "HTTPValidationError" not in schema["components"]["schemas"]
    assert "ErrorOut" in schema["components"]["schemas"]


@pytest.mark.parametrize(
    "bad",
    [
        {"digest": "junk"},
        {"size_bytes": 2**63},
        {"size_bytes": -1},
        {"repository": "bob/bot"},
    ],
)
async def test_register_rejects_bad_fields_without_creating_the_engine(
    bad: dict[str, Any],
) -> None:
    _, headers = await _user()
    body = {
        "name": "bot",
        "version": "v1",
        "repository": "alice/bot",
        "digest": "sha256:" + "a" * 64,
        "options": [],
    }
    async with _client(headers) as client:
        resp = await client.post("/engine/register", json=body | bad)
    _error(resp, 422, "invalid_request")
    assert await Engine.find_all().count() == 0


async def test_invalid_tag_is_quoted() -> None:
    alice, headers = await _user()
    await Engine(name="sf", owner=alice, owner_login="alice").insert()
    async with _client(headers) as client:
        resp = await client.patch("/user/alice/sf", json={"tags": ["ok", "not ok"]})
    assert "'not ok'" in _error(resp, 422, "invalid_request")["message"]


@pytest.mark.parametrize(
    "bad", [{"name": "  "}, {"name": "x" * 65}, {"description": "x" * 501}]
)
async def test_runner_fields_are_bounded(bad: dict[str, str]) -> None:
    alice, headers = await _user()
    runner = await Runner(
        id=uuid4(), owner=alice, owner_login="alice", name="box"
    ).insert()
    async with _client(headers) as client:
        resp = await client.patch(f"/runner/{runner.id}", json=bad)
        trimmed = await client.patch(f"/runner/{runner.id}", json={"name": " den "})
    _error(resp, 422, "invalid_request")
    assert trimmed.json()["name"] == "den"


@pytest.mark.parametrize(
    "bad",
    [
        {"name": " "},
        {"name": "x" * 101},
        {"tc": "banana"},
        {"tc": "0+1"},
        {"tc": "3601"},
        {"tc": "60+61"},
        {"tc": "٣٠"},
        {"tc": "9" * 400},
        {"entries": []},
        {"games_per_pairing": 0},
        # Must be refused before the schedule is built.
        {"games_per_pairing": 10**12},
        {"format": "gauntlet"},
        {"format": "gauntlet", "gauntlet_head_index": 2},
    ],
)
async def test_tournament_fields_are_bounded(bad: dict[str, Any]) -> None:
    _, headers = await _user()
    body = {
        "name": "cup",
        "format": "round_robin",
        "entries": [{"engine_id": str(uuid4())}, {"engine_id": str(uuid4())}],
        "runner_id": str(uuid4()),
    }
    async with _client(headers) as client:
        resp = await client.post("/tournament", json=body | bad)
        valid = await client.post("/tournament", json=body)
    _error(resp, 422, "invalid_request")
    # Only the offline runner is wrong with the base request.
    _error(valid, 503, "runner_unavailable")


async def test_game_references_that_do_not_resolve_are_invalid() -> None:
    alice, headers = await _user()
    empty = await Engine(name="empty", owner=alice, owner_login="alice").insert()
    playable = await Engine(name="sf", owner=alice, owner_login="alice").insert()
    await EngineVersion(
        engine=playable,
        version="v1",
        image_repository="alice/sf",
        image_digest="d",
        options=[],
    ).insert()

    async with _client(headers) as client:
        for engine_id in (uuid4(), empty.id):
            resp = await client.post(
                "/game",
                json={
                    "white_engine_id": str(engine_id),
                    "black_engine_id": str(playable.id),
                    "runner_id": str(uuid4()),
                },
            )
            _error(resp, 422, "invalid_request")


async def test_tournament_games_offset_is_bounded() -> None:
    async with _client() as client:
        resp = await client.get(f"/tournament/{uuid4()}/games?offset={2**63}")
    _error(resp, 422, "invalid_request")
