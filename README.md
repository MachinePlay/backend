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
- [docs/STREAMING.md](docs/STREAMING.md) explains how games are streamed and
  dispatched.

## License

`AGPL-3.0-or-later`; see [LICENSE](LICENSE).
