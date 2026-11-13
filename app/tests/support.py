"""Shared, disposable database and application fixtures for current-backend tests."""

from contextlib import asynccontextmanager
import gc
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import httpx

from app.common import utc_now
from app.db.database import Database

ROOT = Path(__file__).resolve().parents[2]


def successful_payment(request):
    return httpx.Response(201, json={
        **json.loads(request.content), "status": "SUCCEEDED",
        "request_id": request.headers["X-Request-ID"], "created_at": utc_now(),
    })


class DatabaseTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="agentops-test-")
        self.url = "sqlite+aiosqlite:///" + (Path(self.folder.name) / "test.db").as_posix()
        self.env = {**os.environ, "DATABASE_URL": self.url, "TELEMETRY_ENABLED": "0",
                    "LAB_MODE": "0", "PYTHONIOENCODING": "utf-8"}
        self.migrate("upgrade", "head")
        self.db = Database(self.url)

    def migrate(self, *args):
        subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT,
                       env=self.env, check=True, capture_output=True)

    async def asyncTearDown(self):
        await self.db.close()
        # IntegrityError tracebacks may retain SQLite cursors until cyclic GC on Windows.
        gc.collect()
        self.folder.cleanup()

    @asynccontextmanager
    async def client(self, app):
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client
