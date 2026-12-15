from fastapi import APIRouter, Depends

from app.admin import host, service
from app.admin.schemas import AdminUserOut, DiskUsageOut, ResourcesOut
from app.auth.dependencies import require_admin

router = APIRouter(tags=["Admin"], dependencies=[Depends(require_admin)])


@router.get("/admin/resources", response_model=ResourcesOut)
async def resources() -> ResourcesOut:
    """The host's disk, memory, images and database, and each user's share."""
    return await service.resources()


@router.post("/admin/resources/disk", response_model=DiskUsageOut)
async def measure_disk() -> DiskUsageOut:
    """Start a fresh `du` of the configured directories, unless one is running."""
    host.measure()
    return host.disk_usage()


@router.get("/admin/users", response_model=list[AdminUserOut])
async def users() -> list[AdminUserOut]:
    """Every account, newest first."""
    return await service.users()
