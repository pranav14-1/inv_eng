from functools import lru_cache
from urllib.parse import quote

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration comes from environment variables (or a local .env file)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- PostgreSQL -------------------------------------------------------
    # Prefer DATABASE_URL. The individual DB_* variables are still honoured so
    # existing deployments (Render + Neon) keep working without changes.
    database_url: str | None = None
    db_user: str = "postgres"
    db_password: str = "postgres"
    db_host: str = "localhost"
    db_port: int = 5432
    db_name: str = "inventory_db"
    # asyncpg sslmode: disable | prefer | require | verify-full ...
    # "prefer" works for both local Postgres and managed providers such as Neon.
    db_ssl: str = "prefer"
    db_pool_min: int = 2
    db_pool_max: int = 10

    # --- Redis / RabbitMQ ---------------------------------------------------
    redis_url: str = "redis://localhost:6379/0"
    redis_max_connections: int = 200  # per process
    rabbitmq_url: str = "amqp://guest:guest@localhost:5672/"
    orders_queue: str = "inventory.orders"
    # quorum (replicated, supports delivery limits) or classic for brokers without quorum support.
    rabbitmq_queue_type: str = Field(default="quorum", pattern="^(quorum|classic)$")
    # Group-commit publishing: up to N orders per AMQP message, K batches in flight.
    publish_max_batch: int = Field(default=500, ge=1)
    publish_concurrency: int = Field(default=4, ge=1)

    # --- Business rules -----------------------------------------------------
    max_quantity_per_order: int = Field(default=10, ge=1)
    # Max units one user_id may buy per product (0 = unlimited).
    max_per_user: int = Field(default=0, ge=0)
    idempotency_ttl_seconds: int = 24 * 3600
    pending_order_ttl_seconds: int = 3600

    # --- Worker -------------------------------------------------------------
    # Run the queue consumer inside the API process (handy for single-instance
    # free hosting). Set to false and run `python -m app.worker` to scale separately.
    run_worker_in_process: bool = True
    worker_batch_size: int = Field(default=500, ge=1)  # orders per settlement batch
    worker_prefetch: int = Field(default=50, ge=1)  # AMQP messages in flight per consumer
    worker_batch_wait_ms: int = Field(default=20, ge=0)
    worker_max_retries: int = 5  # broker redeliveries before a message is dead-lettered

    # --- HTTP -------------------------------------------------------------------
    admin_api_key: str | None = None  # when unset, admin endpoints are open (demo mode)
    cors_origins: str = "*"
    render_external_url: str | None = None  # enables keep-alive self ping on Render
    log_level: str = "INFO"

    @property
    def dsn(self) -> str:
        if self.database_url:
            return self.database_url
        return (
            f"postgresql://{quote(self.db_user)}:{quote(self.db_password)}"
            f"@{self.db_host}:{self.db_port}/{self.db_name}"
        )

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
