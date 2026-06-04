from fastapi import APIRouter

from app.modules.centers.router import router as centers_router
from app.modules.drones.router import router as drones_router
from app.modules.health.router import router as health_router
from app.modules.orders.router import router as orders_router
from app.modules.users.router import router as auth_router
from app.modules.users.router import users_router

api_router = APIRouter()
api_router.include_router(health_router)
api_router.include_router(auth_router)
api_router.include_router(users_router)
api_router.include_router(orders_router)
api_router.include_router(centers_router)
api_router.include_router(drones_router)
