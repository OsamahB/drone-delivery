import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import api_router
from app.core.config import settings
from app.core.database import engine
from app.core.logging import configure_logging, get_logger
from app.core.redis import redis_pool
from app.modules.drones.location_cache import flush_all_locations, run_location_sweeper

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Manage resources tied to the application lifecycle."""
    # Startup: connections are created lazily by the pools. Start the background
    # sweeper that flushes drones' cached heartbeat positions to the database.
    logger.info("Starting %s (environment=%s)", settings.PROJECT_NAME, settings.ENVIRONMENT)
    sweeper = asyncio.create_task(run_location_sweeper())
    try:
        yield
    finally:
        # Shutdown: stop the sweeper, persist any positions still held in Redis so a
        # restart doesn't lose them, then release database and Redis connections.
        logger.info("Shutting down %s", settings.PROJECT_NAME)
        sweeper.cancel()
        try:
            await sweeper
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Location sweeper exited with an error")
        try:
            flushed = await flush_all_locations()
            if flushed:
                logger.info("Flushed %d cached drone location(s) on shutdown", flushed)
        except Exception:
            logger.exception("Failed to flush cached drone locations on shutdown")
        await engine.dispose()
        await redis_pool.disconnect()


def create_app() -> FastAPI:
    configure_logging()
    app = FastAPI(
        title=settings.PROJECT_NAME,
        debug=settings.DEBUG,
        version="0.1.0",
        lifespan=lifespan,
    )

    if settings.cors_origins:
        allow_all_origins = "*" in settings.cors_origins
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=not allow_all_origins,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    app.include_router(api_router, prefix=settings.API_V1_PREFIX)
    return app


app = create_app()
