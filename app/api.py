from fastapi import APIRouter

from app.modules.drones.router import router as drones_router
from app.modules.health.router import router as health_router

api_router = APIRouter()
api_router.include_router(health_router)
api_router.include_router(drones_router)
