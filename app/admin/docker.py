import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from app.admin.schemas import DockerOut, StaleImageOut
from app.config import settings

logger = logging.getLogger(__name__)


async def images(live: set[str]) -> tuple[DockerOut, set[str]] | None:
    """The daemon's images against `live`, the digests of live engine versions;
    with the digests among them it holds. None if docker can't be reached."""
    transport = httpx.AsyncHTTPTransport(uds=settings.docker_socket)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://docker", timeout=10.0
        ) as client:
            df = (await client.get("/system/df", params={"type": "image"})).json()
            running = (await client.get("/containers/json")).json()
    except (httpx.HTTPError, OSError) as exc:
        logger.info("docker unreachable at %s: %s", settings.docker_socket, exc)
        return None
    raw_images: list[dict[str, Any]] = df.get("Images") or []
    pulled: set[str] = set()
    stale: list[StaleImageOut] = []
    for raw in raw_images:
        held = _digests(raw) & live
        pulled |= held
        if not held:
            stale.append(_stale(raw))
    stale.sort(key=lambda i: i.size_bytes, reverse=True)
    out = DockerOut(
        layers_bytes=df.get("LayersSize") or 0,
        running_containers=len(running),
        images=len(raw_images),
        stale=stale,
    )
    return out, pulled


def _digests(raw: dict[str, Any]) -> set[str]:
    # With the containerd image store the Id is the manifest digest; with the
    # classic one only RepoDigests carry it.
    return {raw["Id"], *(d.rpartition("@")[2] for d in raw.get("RepoDigests") or [])}


def _stale(raw: dict[str, Any]) -> StaleImageOut:
    tags = [t for t in raw.get("RepoTags") or [] if "@" not in t]
    names = tags or [d.partition("@")[0] for d in raw.get("RepoDigests") or []]
    return StaleImageOut(
        id=raw["Id"].removeprefix("sha256:")[:12],
        name=names[0] if names else "<none>",
        created=datetime.fromtimestamp(raw.get("Created") or 0, UTC),
        size_bytes=raw.get("Size") or 0,
        containers=max(raw.get("Containers") or 0, 0),
    )
