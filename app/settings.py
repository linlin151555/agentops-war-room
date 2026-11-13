"""Explicit process configuration; no .env magic outside Docker Compose."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str
    payment_url: str
    payment_timeout: float
    lab_mode: bool
    lab_token: str
    db_pool_size: int = 5
    db_max_overflow: int = 5
    db_pool_timeout: float = 5

    @classmethod
    def from_env(cls):
        return cls(
            database_url=os.getenv("DATABASE_URL", "postgresql+asyncpg://agentops:agentops-local@127.0.0.1:5433/agentops_lab_week02"),
            payment_url=os.getenv("PAYMENT_BASE_URL", "http://127.0.0.1:8002"),
            payment_timeout=float(os.getenv("PAYMENT_TIMEOUT_SECONDS", "3")),
            lab_mode=os.getenv("LAB_MODE", "0") == "1",
            lab_token=os.getenv("LAB_TOKEN", ""),
            db_pool_size=int(os.getenv("DB_POOL_SIZE", "5")),
            db_max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "5")),
            db_pool_timeout=float(os.getenv("DB_POOL_TIMEOUT_SECONDS", "5")),
        )
