from datetime import datetime

from app.schemas import ResponseModel


class DiskOut(ResponseModel):
    total_bytes: int
    used_bytes: int
    free_bytes: int


class MemoryOut(ResponseModel):
    total_bytes: int
    available_bytes: int
    swap_total_bytes: int
    swap_free_bytes: int


class ServiceMemoryOut(ResponseModel):
    """A systemd unit's cgroup; all engine containers together are one row."""

    name: str
    memory_bytes: int
    swap_bytes: int


class HostOut(ResponseModel):
    hostname: str
    cpus: int
    load: list[float]
    uptime_seconds: float
    disk: DiskOut
    memory: MemoryOut
    services: list[ServiceMemoryOut]


class PathSizeOut(ResponseModel):
    path: str
    # None until measured, or if du couldn't read it.
    bytes: int | None


class DiskUsageOut(ResponseModel):
    """`du` over the configured directories, cached: it takes ~20s on prod."""

    paths: list[PathSizeOut]
    measured_at: datetime | None
    measuring: bool


class VersionRefOut(ResponseModel):
    owner_login: str
    engine: str
    version: str


class DockerImageOut(ResponseModel):
    id: str
    name: str
    created: datetime
    size_bytes: int
    # Bytes no other image on this host shares.
    unique_bytes: int
    containers: int
    # None: no live engine version is this image, so pruning it loses nothing.
    version: VersionRefOut | None


class DockerOut(ResponseModel):
    """The docker daemon beside the backend: on prod, the runner's image cache."""

    layers_bytes: int
    running_containers: int
    images: list[DockerImageOut]


class RegistryOut(ResponseModel):
    configured: bool
    # Distinct blobs referenced by live versions; the registry's directory also
    # holds what GC hasn't collected yet.
    referenced_bytes: int
    versions: int
    # Versions whose manifest the registry didn't serve.
    missing_versions: int


class CollectionOut(ResponseModel):
    name: str
    count: int
    data_bytes: int
    storage_bytes: int
    index_bytes: int


class MongoOut(ResponseModel):
    data_bytes: int
    storage_bytes: int
    index_bytes: int
    collections: list[CollectionOut]


class UserUsageOut(ResponseModel):
    login: str
    engines: int
    versions: int
    # Distinct registry blobs across the user's versions, compressed.
    registry_bytes: int
    # Of those, the blobs no other user's version references.
    registry_exclusive_bytes: int
    games: int
    game_bytes: int
    tournaments: int
    runners: int


class ResourcesOut(ResponseModel):
    host: HostOut
    disk_usage: DiskUsageOut
    registry: RegistryOut
    # None when the daemon can't be reached.
    docker: DockerOut | None
    mongo: MongoOut
    users: list[UserUsageOut]
