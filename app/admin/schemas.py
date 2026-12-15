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


class StaleImageOut(ResponseModel):
    """An image on this host that no live engine version is: pruning it loses
    nothing."""

    id: str
    name: str
    created: datetime
    size_bytes: int
    containers: int


class DockerOut(ResponseModel):
    """The docker daemon beside the backend: on prod, the runner's image cache."""

    layers_bytes: int
    running_containers: int
    images: int
    stale: list[StaleImageOut]


class RegistryOut(ResponseModel):
    # Distinct blobs of all live versions; the registry's directory also holds
    # what GC hasn't collected yet.
    referenced_bytes: int
    versions: int
    # Versions registered without their blob sizes.
    unsized_versions: int


class EngineUsageOut(ResponseModel):
    owner_login: str
    name: str
    versions: int
    # Distinct registry blobs across its versions.
    registry_bytes: int
    unsized_versions: int
    # Versions whose image the docker daemon on this host holds.
    pulled_versions: int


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
    engines: list[EngineUsageOut]


class AdminUserOut(ResponseModel):
    login: str
    name: str | None
    avatar_url: str
    # None for a service account, and until a user signs in after the login
    # was first recorded.
    github_login: str | None
    is_admin: bool
    created_at: datetime
