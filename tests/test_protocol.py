"""Contract tests: what each supported protocol version's clients send and
expect still means the same to today's schemas. Record `protocol/<PROTOCOL>.json`
before releasing a new version, and never edit a released one."""

import json
from pathlib import Path
from typing import Any, TypeAliasType, get_args

import pytest
from machineplay import play_protocol as play, schemas
from machineplay.schemas import PROTOCOL, REFUSED, protocol_tuple

from app import ws as app_ws
from app.auth.tokens import mint_token
from app.users.models import User
from tests.fakes import FakeWS

RECORDED = {
    path.stem: json.loads(path.read_text())
    for path in Path(__file__).with_name("protocol").glob("*.json")
}
SUPPORTED = sorted(
    (v for v in RECORDED if protocol_tuple(v) >= protocol_tuple(app_ws.MIN_PROTOCOL)),
    key=protocol_tuple,
)

PARSERS = {
    ("runner", "sends"): schemas.parse_runner,
    ("runner", "receives"): schemas.parse_backend,
    ("play", "sends"): play.parse_host,
    ("play", "receives"): play.parse_backend,
}


def _contains(new: Any, old: Any) -> bool:
    """Whether `new` keeps every field of `old`, with the same value."""
    if isinstance(old, dict):
        return isinstance(new, dict) and all(
            key in new and _contains(new[key], value) for key, value in old.items()
        )
    if isinstance(old, list):
        return (
            isinstance(new, list)
            and len(new) == len(old)
            and all(map(_contains, new, old))
        )
    return bool(new == old)


def _cases() -> list[Any]:
    return [
        pytest.param(
            socket, direction, message, id=f"{v}-{socket}-{direction}-{message['type']}"
        )
        for v in SUPPORTED
        for (socket, direction) in PARSERS
        for message in RECORDED[v][socket][direction]
    ]


def test_the_current_protocol_is_recorded() -> None:
    assert PROTOCOL in RECORDED, f"record tests/protocol/{PROTOCOL}.json"
    assert SUPPORTED[-1] == PROTOCOL


@pytest.mark.parametrize(("socket", "direction", "message"), _cases())
def test_recorded_messages_still_parse(
    socket: str, direction: str, message: dict[str, Any]
) -> None:
    parsed = PARSERS[socket, direction](json.dumps(message))
    assert parsed is not None
    assert _contains(parsed.model_dump(mode="json"), message)


def _types(alias: TypeAliasType) -> set[str]:
    types = set()
    for member in get_args(alias.__value__):
        if isinstance(member, TypeAliasType):
            types |= _types(member)
        else:
            types.add(member.model_fields["type"].default)
    return types


def test_the_current_recording_covers_every_message() -> None:
    recorded = RECORDED[PROTOCOL]

    def types(socket: str, direction: str) -> set[str]:
        return {m["type"] for m in recorded[socket][direction]}

    assert types("runner", "sends") == _types(schemas.RunnerMessage)
    assert types("runner", "receives") == _types(schemas.BackendMessage)
    assert types("play", "sends") == _types(play.HostMessage)
    assert types("play", "receives") == _types(play.BackendMessage)


@pytest.mark.parametrize(
    "hello",
    [
        # 0.3.0's `machineplay play`: an integer protocol.
        {"type": "hello", "protocol": 1, "name": "engine"},
        {"type": "hello", "name": "engine"},
        {"type": "hello", "protocol": "0.9", "version": "0.3.9", "name": "engine"},
    ],
)
async def test_an_old_client_is_refused(hello: dict[str, Any]) -> None:
    user = await User(github_id=1, login="alice").insert()
    ws = FakeWS([json.dumps(hello)], f"Bearer {await mint_token(user)}")
    assert await app_ws.accept(ws, play.Hello) is None  # type: ignore[arg-type]
    assert ws.closed == (REFUSED, app_ws.UPGRADE)


async def test_a_current_client_is_accepted() -> None:
    user = await User(github_id=1, login="alice").insert()
    hello = play.Hello(protocol=PROTOCOL, version="0.4.0", name="engine")
    ws = FakeWS([hello.model_dump_json()], f"Bearer {await mint_token(user)}")
    opened = await app_ws.accept(ws, play.Hello)  # type: ignore[arg-type]
    assert opened is not None and opened[1] == hello
    assert ws.closed is None
