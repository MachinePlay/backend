"""What the frontend (a checkout next to this repo) copies from the backend."""

import json
import re
from pathlib import Path
from typing import Any

import pytest

from app.books.service import NO_BOOK
from app.fields import DEFAULT_ENGINE_MEMORY_MB
from app.main import app
from app.ratings import service as ratings
from app.tournaments import standings
from app.tournaments.schemas import MAX_GAMES_PER_TOURNAMENT
from app.users.deletion import DELETED_LOGIN

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
needs_frontend = pytest.mark.skipif(
    not FRONTEND.exists(), reason="no frontend checkout next to the backend"
)


def _refs(node: Any, schemas: dict[str, Any], seen: set[str]) -> set[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref":
                name = value.rsplit("/", 1)[-1]
                if name not in seen:
                    seen.add(name)
                    _refs(schemas[name], schemas, seen)
            else:
                _refs(value, schemas, seen)
    elif isinstance(node, list):
        for value in node:
            _refs(value, schemas, seen)
    return seen


def test_response_fields_are_required() -> None:
    spec = app.openapi()
    schemas = spec["components"]["schemas"]
    responses = [
        op["responses"] for ops in spec["paths"].values() for op in ops.values()
    ]
    optional = {
        name: sorted(
            set(schemas[name].get("properties", {}))
            - set(schemas[name].get("required", []))
        )
        for name in _refs(responses, schemas, set())
    }
    assert {name: fields for name, fields in optional.items() if fields} == {}, (
        "subclass ResponseModel (app/schemas.py)"
    )


@needs_frontend
def test_frontend_schema_is_current() -> None:
    schema = json.loads((FRONTEND / "openapi.json").read_text())
    assert schema == app.openapi(), "run `just gen-api`"


@needs_frontend
def test_frontend_mirrors_match() -> None:
    source = (FRONTEND / "src" / "mirrors.ts").read_text()
    mirrors = {
        name: json.loads(value.replace("'", '"'))
        for name, value in re.findall(
            r"^export const (\w+) = (.+)$", source, re.MULTILINE
        )
    }
    assert mirrors == {
        "MAX_GAMES_PER_TOURNAMENT": MAX_GAMES_PER_TOURNAMENT,
        "NO_BOOK": NO_BOOK,
        "DELETED_LOGIN": DELETED_LOGIN,
        "CATEGORY_MOVES": ratings.CATEGORY_MOVES,
        "ULTRABULLET_UNDER_SECONDS": ratings.ULTRABULLET_UNDER_SECONDS,
        "BULLET_UNDER_SECONDS": ratings.BULLET_UNDER_SECONDS,
        "BLITZ_UNDER_SECONDS": ratings.BLITZ_UNDER_SECONDS,
        "RAPID_UNDER_SECONDS": ratings.RAPID_UNDER_SECONDS,
        "ETA_MOVES_PER_SIDE": standings.ETA_MOVES_PER_SIDE,
        "ETA_STARTUP_SECONDS": standings.ETA_STARTUP_SECONDS,
        "DEFAULT_ENGINE_MEMORY_MB": DEFAULT_ENGINE_MEMORY_MB,
    }
