from functools import lru_cache
from urllib.parse import quote_plus

from pydantic import SecretStr, computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings, loaded from environment variables / .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # Application
    PROJECT_NAME: str = "Drone Delivery API"
    ENVIRONMENT: str = "development"
    DEBUG: bool = False
    API_V1_PREFIX: str = "/api/v1"

    # Logging
    LOG_LEVEL: str = "INFO"
    LOG_JSON: bool = False

    # CORS (comma-separated string in env, e.g. "https://a.com,https://b.com" or "*")
    BACKEND_CORS_ORIGINS: str = "*"

    # JWT / Authentication
    JWT_SECRET_KEY: SecretStr
    JWT_ALGORITHM: str = "HS256"
    JWT_ISSUER: str = "drone-delivery-api"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60

    # PostgreSQL
    POSTGRES_HOST: str
    POSTGRES_PORT: int
    POSTGRES_USER: str
    POSTGRES_PASSWORD: SecretStr
    POSTGRES_DB: str

    # Redis
    REDIS_HOST: str
    REDIS_PORT: int
    REDIS_DB: int
    REDIS_PASSWORD: SecretStr | None = None

    # How long to keep waiting for a drone to free up before giving up on a job
    ASSIGN_WAIT_TIMEOUT_SECONDS: int = 15 * 60
    # how often to re-check availability while waiting.
    ASSIGN_WAIT_POLL_SECONDS: int = 10

    # Assumed cruising speed of a drone, used to estimate delivery ETAs.
    DRONE_SPEED_KMPH: float = 60.0

    # Drone heartbeats cache the latest position in Redis instead of writing the
    # database on every beat. A drone's last position is flushed to Postgres only
    # once it has gone DRONE_LOCATION_STALE_SECONDS without a new heartbeat; a
    # background sweeper does the flushing every DRONE_LOCATION_SWEEP_SECONDS.
    DRONE_LOCATION_STALE_SECONDS: int = 2 * 60
    DRONE_LOCATION_SWEEP_SECONDS: int = 60

    # How often the order-tracking stream emits a fresh location snapshot.
    ORDER_TRACK_INTERVAL_SECONDS: float = 2.0
    # Hard cap on a single tracking stream's lifetime, so an order that never reaches a
    # terminal state (e.g. a PENDING order no drone ever takes) can't hold a connection
    # open indefinitely. Clients may reconnect to keep following.
    ORDER_TRACK_MAX_SECONDS: float = 30 * 60

    @computed_field  # type: ignore[prop-decorator]
    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.BACKEND_CORS_ORIGINS.split(",") if origin.strip()]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def DATABASE_URL(self) -> str:
        user = quote_plus(self.POSTGRES_USER)
        password = quote_plus(self.POSTGRES_PASSWORD.get_secret_value())
        return f"postgresql+asyncpg://{user}:{password}" f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def REDIS_URL(self) -> str:
        auth = ""
        if self.REDIS_PASSWORD:
            auth = f":{quote_plus(self.REDIS_PASSWORD.get_secret_value())}@"
        return f"redis://{auth}{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB}"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
