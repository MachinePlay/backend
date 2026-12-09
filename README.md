# MachinePlay Backend

The API server behind [machineplay.org](https://machineplay.org): FastAPI and
MongoDB (Beanie).

## Local development

Needs [uv](https://docs.astral.sh/uv/), [just](https://just.systems/) and
Docker. Clone
[machineplay](https://github.com/MachinePlay/machineplay) next to this repo:
the backend installs it from `../machineplay` for the shared WebSocket schemas.

```sh
git clone https://github.com/MachinePlay/backend.git
git clone https://github.com/MachinePlay/machineplay.git
cd backend
cp .env.example .env
docker run -d --name machineplay-mongo -p 127.0.0.1:27017:27017 mongo:7
just run
```

The API is on <http://localhost:8000>, with its docs at `/docs`. Run the
[frontend](https://github.com/MachinePlay/frontend) on `localhost:5173`, the
only local origin CORS allows by default. Logging in needs a GitHub OAuth app;
`.env.example` says how to set one up.

To upload engines and play games locally, start a registry with
`just registry` and point the CLI and runner at the local stack with
machineplay's own `.env.example`.

- `just test` runs the tests; they start their own MongoDB in Docker.
- `uv run pre-commit install` sets up ruff and mypy on commit.
- `just migrate` applies pending [migrations](migrations/README.md).
- `uv run python -m app.service_account <handle>` creates an account nobody
  signs in to, reserved handles allowed, and prints an API token for it.
- [docs/STREAMING.md](docs/STREAMING.md) explains how games are streamed and
  dispatched.

## Layout

`app/` is split by domain (`engines/`, `games/`, `tournaments/`, …). A module
has whichever of these it needs:

- `models.py`: Beanie documents and their embedded models.
- `schemas.py`: request and response bodies, including the rules for each field.
  Response bodies subclass `app.schemas.ResponseModel`.
- `queries.py`: reads only.
- `service.py`, or files named for what they do: everything else.
- `router.py`: HTTP routes, no logic. `app/main.py` includes each router.

Every error response has the shape of `ErrorOut` (`app/errors.py`). Raise an
exception from `app/exceptions.py`: `InvalidError` (422) when the request itself
is wrong, `NotFoundError` (404) only for what the URL names, `ConflictError`
(409) when the request clashes with existing state.
Where a unique index guards a write, wrap the write in `unique_or_conflict`
(`app/documents.py`) instead of checking first: a check can race.

To keep imports from going in circles, `__init__.py` stays empty, models import
only other models, and queries never import a service that imports queries.

## License

`AGPL-3.0-or-later`; see [LICENSE](LICENSE).
