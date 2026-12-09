"""Record each version's declared UCI options, read from its image's reply to
`uci` (`020_engine_options.json`, `option` lines by digest)."""

import json
from pathlib import Path
from typing import Any

from machineplay.uci import parse_option
from pymongo.asynchronous.database import AsyncDatabase

LINES: dict[str, list[str]] = json.loads(
    Path(__file__).with_suffix(".json").read_text()
)


async def migrate(database: AsyncDatabase[dict[str, Any]]) -> None:
    versions = database["EngineVersion"]
    unknown = [
        f"{v['image_repository']}@{v['image_digest']}"
        async for v in versions.find({"options": {"$exists": False}})
        if v["image_digest"] not in LINES
    ]
    if unknown:
        raise RuntimeError(f"no recorded options for {', '.join(unknown)}")
    filled = 0
    for digest, lines in LINES.items():
        options = [o.model_dump() for line in lines if (o := parse_option(line))]
        result = await versions.update_many(
            {"image_digest": digest, "options": {"$exists": False}},
            {"$set": {"options": options}},
        )
        filled += result.modified_count
    print(f"engine options: {filled} version(s)")
