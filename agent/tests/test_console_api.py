"""控制台接口回归，使用临时文件和 SQLite，不启动后台工作流。"""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx
from starlette.datastructures import State

from agent.api import app
from agent.investigation.service import InvestigationService
from agent.recovery.service import RecoveryService
from agent.recovery.store import RecoveryStore
from agent.storage import EvidenceStore
from agent.tests.fixtures import incident


class ConsoleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.service = InvestigationService(self.root)
        self.store = RecoveryStore(self.root / "test.db")
        state = State(dict(investigations=self.service, recovery=RecoveryService(self.store, None)))
        self.enterContext(patch.object(app, "state", state))
        self.enterContext(patch.dict(os.environ, WAR_ROOM_TOKEN="test-only", WAR_ROOM_ACTOR="operator"))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ))

    def job(self, incident_id, day):
        store = EvidenceStore(self.service.investigation_dir)
        self.service._save_job(dict(
            incident_id=incident_id, investigation_id=store.investigation_id,
            request_key=str(uuid4()), status="completed", workflow="single",
            updated_at=f"2026-12-{day:02d}T12:00:00+00:00",
        ))
        return store

    async def test_history_survives_reload_and_is_grouped_newest_first(self):
        self.assertEqual((await self.client.get("/incidents")).json(), {"items": []})
        response = await self.client.post("/incidents", json=incident().model_dump(mode="json"))
        first = response.json()["incident_id"]
        other = self.service.create_incident(incident()).incident_id
        new, old = self.job(first, 2), self.job(first, 1)
        app.state.investigations = InvestigationService(self.root)
        items = (await self.client.get("/incidents")).json()["items"]
        history = {i["incident_id"]: i["investigations"] for i in items}
        self.assertEqual(history[other], [])
        self.assertEqual([j["investigation_id"] for j in history[first]],
                         [new.investigation_id, old.investigation_id])
        self.assertNotIn("request_key", history[first][0])

    async def test_events_and_evidence_are_scoped_to_one_job(self):
        first, second = [self.job(self.service.create_incident(incident()).incident_id, 1)
                         for _ in range(2)]
        for store, marker in [(first, "A"), (second, "B")]:
            (store.folder / "events.jsonl").write_text('{"id":"%s"}\n' % marker, encoding="utf-8")
            (store.folder / "evidence.json").write_text('{"id":"%s"}' % marker, encoding="utf-8")
        for store, marker in [(second, "B"), (first, "A")]:
            url = f"/investigations/{store.investigation_id}"
            self.assertEqual((await self.client.get(url + "/events")).json(), [{"id": marker}])
            self.assertEqual((await self.client.get(url + "/evidence")).json(), {"id": marker})
        for suffix in ("events", "evidence", "report"):
            self.assertEqual((await self.client.get(f"/investigations/missing/{suffix}")).status_code, 404)

    async def test_reader_waits_for_complete_utf8_line(self):
        job = self.job(self.service.create_incident(incident()).incident_id, 1)
        url = f"/investigations/{job.investigation_id}/events"
        self.assertEqual((await self.client.get(url)).json(), [])
        path = job.folder / "events.jsonl"
        line = '{"id":"调查"}\n'.encode()
        path.write_bytes(b'{"id":1}\n' + line[:-5])
        self.assertEqual((await self.client.get(url)).json(), [{"id": 1}])
        with path.open("ab") as stream:
            stream.write(line[-5:])
        self.assertEqual((await self.client.get(url)).json(), [{"id": 1}, {"id": "调查"}])

    async def test_recovery_history_requires_token_and_filters_by_incident(self):
        first = self.service.create_incident(incident()).incident_id
        second = self.service.create_incident(incident()).incident_id
        task = self.store.create_task(first, str(uuid4()))["remediation_id"]
        self.store.update_task(task, "completed")
        self.store.create_task(second, str(uuid4()))
        url = f"/incidents/{first}/remediations"
        self.assertEqual((await self.client.get(url)).status_code, 401)
        self.client.headers["X-War-Room-Token"] = "test-only"
        items = (await self.client.get(url)).json()["items"]
        self.assertEqual([r["remediation_id"] for r in items], [task])
        self.assertEqual((await self.client.get("/incidents/missing/remediations")).status_code, 404)
