# Migrations

Scripts named `NNN_description.py`, each defining:

```python
async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None: ...
```

`python -m app.migrate` runs, in name order, those the `migrations`
collection hasn't recorded, and records each once it succeeds
(`--pending` only lists them). Beanie models work inside a migration, but
their indexes aren't built until the app starts, so a migration can fix the
data a new unique index needs. A failed migration isn't recorded and reruns
from the start next time, so keep each one idempotent.

Locally, from `backend/`: `just migrate`.

On production, `just deploy` handles it. When migrations are pending it stops
the backend, takes a backup, migrates and starts the backend again. Backups
are `mongodump` archives in `/var/backups/machineplay` on the VPS, and only
the newest two are kept; `just backup` takes one by hand. If a migration
fails, the backend stays stopped. Fix it and deploy again, or restore, with
`/etc/machineplay/backend.env` loaded:

```sh
mongorestore --uri="$MONGO_URL" --drop --gzip --archive=/var/backups/machineplay/<file>
```
