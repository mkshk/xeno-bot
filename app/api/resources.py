from fastapi import APIRouter

from app.resources.gpu_manager import gpu_manager

router = APIRouter()


@router.get("/system/resources")
async def get_system_resources():
    return gpu_manager.get_resource_summary()
