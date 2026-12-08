import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from app.admin.schemas import DockerImageOut, DockerOut, VersionRefOut
from app.config import settings

logger = logging.getLogger(__name__)


async def images(versions: dict[str, VersionRefOut]) -> DockerOut | None:
    """`versions` maps image digests to the engine versions they are."""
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
    return DockerOut(
        layers_bytes=df.get("LayersSize") or 0,
        running_containers=len(running),
        images=sorted(
            (_image(i, versions) for i in df.get("Images") or []),
            key=lambda i: i.size_bytes,
            reverse=True,
        ),
    )


def _image(raw: dict[str, Any], versions: dict[str, VersionRefOut]) -> DockerImageOut:
    repo_digests: list[str] = raw.get("RepoDigests") or []
    tags = [t for t in raw.get("RepoTags") or [] if "@" not in t]
    # With the containerd image store the Id is the manifest digest; with the
    # classic one only RepoDigests carry it.
    digests = [raw["Id"], *(d.rpartition("@")[2] for d in repo_digests)]
    version = next((versions[d] for d in digests if d in versions), None)
    names = tags or [d.partition("@")[0] for d in repo_digests]
    size = raw.get("Size") or 0
    shared = raw.get("SharedSize") or 0
    return DockerImageOut(
        id=raw["Id"].removeprefix("sha256:")[:12],
        name=names[0] if names else "<none>",
        created=datetime.fromtimestamp(raw.get("Created") or 0, UTC),
        size_bytes=size,
        unique_bytes=size - shared if shared >= 0 else size,
        containers=max(raw.get("Containers") or 0, 0),
        version=version,
    )
