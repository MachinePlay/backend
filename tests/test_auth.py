import asyncio
import json
from base64 import b64encode
from datetime import timedelta
from typing import Any
from uuid import uuid4

from httpx import ASGITransport, AsyncClient, Response
from itsdangerous import TimestampSigner

from app.auth.models import ApiToken
from app.auth.tokens import LAST_USED_THROTTLE, mint_token, user_from_token
from app.config import settings
from app.documents import ref_field, utcnow
from app.engines.models import Engine
from app.main import app
from app.runners.models import Runner
from app.tournaments.models import Tournament, TournamentFormat
from app.users.models import User
from tests import factories


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _session_cookie(data: dict[str, Any]) -> str:
    """Forge a session cookie the way Starlette's SessionMiddleware signs it."""
    payload = b64encode(json.dumps(data).encode("utf-8"))
    return TimestampSigner(settings.secret_key).sign(payload).decode("utf-8")


PENDING = {
    "pending_signup": {
        "github_id": 4242,
        "login": "NewUser",
        "name": "New User",
        "avatar_url": "https://example.com/a.png",
    }
}


async def test_pending_requires_signup_in_progress() -> None:
    async with _client() as client:
        assert (await client.get("/auth/pending")).status_code == 401
        resp = await client.post("/auth/register", json={"login": "foo"})
    assert resp.status_code == 401


async def test_pending_suggests_lowercased_github_login() -> None:
    async with _client() as client:
        client.cookies.set("session", _session_cookie(PENDING))
        resp = await client.get("/auth/pending")
    assert resp.status_code == 200
    assert resp.json()["suggested_login"] == "newuser"


async def test_register_creates_user_and_logs_in() -> None:
    async with _client() as client:
        client.cookies.set("session", _session_cookie(PENDING))
        resp = await client.post("/auth/register", json={"login": "My-Handle"})
        assert resp.status_code == 200
        assert resp.json()["login"] == "my-handle"
        # The session now carries user_id, so /me works.
        me = await client.get("/me")
    assert me.status_code == 200
    assert me.json()["github_id"] == 4242

    user = await User.find_one(User.github_id == 4242)
    assert user is not None and user.login == "my-handle"
    assert user.github_login == "NewUser"


async def test_register_rejects_invalid_and_taken_handles() -> None:
    # The request is lowercased before matching.
    await User(github_id=1, login="taken").insert()

    for bad in ["", "-foo", "foo-", "fo--o", "Foo!", "a" * 33]:
        async with _client() as client:
            client.cookies.set("session", _session_cookie(PENDING))
            resp = await client.post("/auth/register", json={"login": bad})
        assert resp.status_code == 422, bad

    # Reserved, then case-insensitive collisions.
    for taken in ["machineplay", "taken", "Taken", "TAKEN"]:
        async with _client() as client:
            client.cookies.set("session", _session_cookie(PENDING))
            resp = await client.post("/auth/register", json={"login": taken})
        assert resp.status_code == 409, taken


async def _register(github_id: int, login: str) -> Response:
    pending = {**PENDING["pending_signup"], "github_id": github_id}
    async with _client() as client:
        client.cookies.set("session", _session_cookie({"pending_signup": pending}))
        return await client.post("/auth/register", json={"login": login})


async def test_register_again_logs_in_the_existing_user() -> None:
    assert (await _register(1, "bob")).status_code == 200
    for login in ["bob", "other"]:
        again = await _register(1, login)
        assert (again.status_code, again.json()["login"]) == (200, "bob")
    assert await User.count() == 1


async def test_concurrent_registers_of_one_handle_conflict() -> None:
    responses = await asyncio.gather(_register(1, "bob"), _register(2, "bob"))
    assert sorted(r.status_code for r in responses) == [200, 409]
    [loser] = [r for r in responses if r.status_code == 409]
    assert loser.json()["error"]["message"] == "handle 'bob' is already taken"
    assert await User.count() == 1


async def test_token_list_and_revoke() -> None:
    user = await User(github_id=7, login="tokenuser").insert()
    plaintext = await mint_token(user)
    headers = {"Authorization": f"Bearer {plaintext}"}

    async with _client() as client:
        listed = await client.get("/me/tokens", headers=headers)
        assert listed.status_code == 200
        tokens = listed.json()
        assert len(tokens) == 1
        assert plaintext.startswith(tokens[0]["prefix"])

        # Another user's token must be invisible / unrevokable.
        other = await User(github_id=8, login="other").insert()
        other_token = await mint_token(other)
        other_headers = {"Authorization": f"Bearer {other_token}"}
        denied = await client.delete(
            f"/me/tokens/{tokens[0]['id']}", headers=other_headers
        )
        assert denied.status_code == 404

        revoked = await client.delete(f"/me/tokens/{tokens[0]['id']}", headers=headers)
        assert revoked.status_code == 204
        # The revoked token no longer authenticates.
        assert (await client.get("/me", headers=headers)).status_code == 401


async def test_user_from_token_throttles_last_used_writes() -> None:
    user = await User(github_id=21, login="throttle").insert()
    plaintext = await mint_token(user)

    async def stored_last_used() -> Any:
        token = await ApiToken.find_one(ref_field(ApiToken.user) == user.id)
        assert token is not None
        return token.last_used_at

    # First use stamps last_used_at (it was None on mint).
    assert await user_from_token(plaintext) is not None
    first = await stored_last_used()
    assert first is not None

    # A second use within the throttle window must not write again.
    assert await user_from_token(plaintext) is not None
    assert await stored_last_used() == first

    # Backdate past the window; the next use refreshes the timestamp.
    token = await ApiToken.find_one(ref_field(ApiToken.user) == user.id)
    assert token is not None
    stale = utcnow() - LAST_USED_THROTTLE - timedelta(seconds=1)
    await token.set({ApiToken.last_used_at: stale})

    assert await user_from_token(plaintext) is not None
    refreshed = await stored_last_used()
    assert refreshed is not None and refreshed > stale


async def test_user_profile() -> None:
    user = await User(github_id=9, login="profiled").insert()
    engine = await Engine(name="bot", owner=user, owner_login=user.login).insert()
    await factories.game(engine).insert()

    async with _client() as client:
        missing = await client.get("/user/nobody")
        assert missing.status_code == 404
        resp = await client.get("/user/PROFILED")  # case-insensitive
    assert resp.status_code == 200
    body = resp.json()
    assert body["login"] == "profiled"
    assert [e["name"] for e in body["engines"]] == ["bot"]
    assert len(body["games"]) == 1


async def test_engine_by_name() -> None:
    user = await User(github_id=10, login="owner").insert()
    engine = await Engine(name="my-bot", owner=user, owner_login=user.login).insert()
    await factories.game(engine).insert()

    async with _client() as client:
        resp = await client.get("/user/OWNER/MY-BOT")  # case-insensitive
        missing = await client.get("/user/owner/no-such-engine")
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "my-bot"
    assert body["owner_login"] == "owner"
    assert len(body["games"]) == 1
    assert missing.status_code == 404


async def test_register_engine_rejects_bad_names() -> None:
    user = await User(github_id=11, login="uploader").insert()
    token = await mint_token(user)
    headers = {"Authorization": f"Bearer {token}"}

    async with _client() as client:
        for bad in ["-bot", "bot-", "bo..t", "bot!", "a" * 65]:
            resp = await client.post(
                "/engine/register",
                headers=headers,
                json={
                    "name": bad,
                    "version": "v1",
                    "repository": "uploader/bot",
                    "digest": "sha256:" + "a" * 64,
                    "options": [],
                },
            )
            assert resp.status_code == 422, bad

        # Names are lowercased, not rejected, on case mismatch.
        ok = await client.post(
            "/engine/register",
            headers=headers,
            json={
                "name": "MyBot",
                "version": "v1",
                "repository": "uploader/mybot",
                "digest": "sha256:" + "a" * 64,
                "options": [],
            },
        )
    assert ok.status_code == 200
    body = ok.json()
    assert body["name"] == "mybot"
    assert body["url"].endswith("/uploader/mybot")


async def test_handle_check() -> None:
    await User(github_id=1, login="taken").insert()

    async with _client() as client:
        free = (await client.get("/auth/handle/Fresh-One")).json()
        taken = (await client.get("/auth/handle/TAKEN")).json()
        reserved = (await client.get("/auth/handle/docs")).json()
        invalid = (await client.get("/auth/handle/-bad")).json()

    assert free == {"available": True, "reason": None}
    assert taken["available"] is False and "taken" in taken["reason"]
    assert reserved["available"] is False and "reserved" in reserved["reason"]
    assert invalid["available"] is False and "1-32" in invalid["reason"]


async def test_profile_lists_runners_and_counts_tournaments() -> None:
    user = await User(github_id=9, login="owner").insert()
    await Runner(id=uuid4(), owner=user, owner_login="owner", name="box").insert()
    await Tournament(
        name="t",
        creator=user,
        created_by="owner",
        runner=Runner.link_from_id(uuid4()),
        tc="10+0.1",
        format=TournamentFormat.ROUND_ROBIN,
        games_per_pairing=1,
    ).insert()

    async with _client() as client:
        body = (await client.get("/user/owner")).json()

    assert [r["name"] for r in body["runners"]] == ["box"]
    assert body["tournament_count"] == 1
