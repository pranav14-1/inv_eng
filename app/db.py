import logging
import ssl as ssl_lib
from pathlib import Path

import asyncpg

from app.config import Settings

log = logging.getLogger(__name__)

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()
# Arbitrary constant: serialises schema creation when several processes start at once.
SCHEMA_LOCK_ID = 74_210_001


def _ssl_arg(mode: str):
    mode = mode.lower()
    if mode in ("disable", "false", "off", "0"):
        return False
    if mode in ("require", "true", "on", "1"):
        # Encrypt without verifying the certificate (same behaviour as the old
        # `rejectUnauthorized: false`), but only when explicitly asked for.
        ctx = ssl_lib.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl_lib.CERT_NONE
        return ctx
    return mode  # prefer / allow / verify-ca / verify-full are understood by asyncpg


async def create_pool(settings: Settings) -> asyncpg.Pool:
    kwargs = {}
    if "sslmode=" not in settings.dsn:
        kwargs["ssl"] = _ssl_arg(settings.db_ssl)
    return await asyncpg.create_pool(
        settings.dsn,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        command_timeout=10,
        **kwargs,
    )


async def init_schema(pool: asyncpg.Pool) -> None:
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", SCHEMA_LOCK_ID)
        await conn.execute(SCHEMA)
        # Seed the demo product so a fresh database works out of the box.
        await conn.execute(
            """
            INSERT INTO products (name, stock_quantity)
            SELECT 'Flash Sale Item', 100
            WHERE NOT EXISTS (SELECT 1 FROM products)
            """
        )
    log.info("Database schema ready")
