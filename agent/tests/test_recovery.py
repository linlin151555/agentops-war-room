"""阶段 E 的离线联调。使用真实 API、恢复图和两个临时 SQLite 文件。"""

import asyncio
import os
import subprocess
import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import httpx
from pydantic import ValidationError

from agent import api
from agent.recovery import graph, verification
from agent.recovery.actions import ActionRejected, prepare_action
from agent.scripts import recovery_acceptance as acceptance
from agent.investigation.service import InvestigationService
from agent.storage import EvidenceStore
from agent.tests.fixtures import START, END, incident, log_payload
from app.models import FaultSettings


def save_log(store, service, request_id="req-1"):
    row = {"service_name": service, "request_id": request_id}
    if service == "order":
        row["event"] = "payment_timeout"
    else:
        row.update(event="request_completed", method="POST", path="/payments", duration_ms=5000)
    return store.save(
        source="loki", kind="logs", service=service, start=START, end=END,
        query={"event": row["event"]}, payload=log_payload(row), summary="fixture",
        observations={"logs": [row]}, quality="observed",
    )


class PolicyTests(unittest.TestCase):
    def test_invalid_inputs_and_corrupt_archive(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = EvidenceStore(root)
        order = save_log(store, "order")
        payment = save_log(store, "payment")
        other = save_log(EvidenceStore(root), "payment", "foreign")
        unrelated = save_log(store, "payment", "unrelated")
        data = dict(action="restore_payment_baseline", target="payment", reason="timeout",
                    baseline_id="payment_baseline_v1", evidence_ids=[order.evidence_id, payment.evidence_id])

        def prepare(**changes):
            return prepare_action({**data, **changes}, remediation_id="rem_test", store=store,
                                  current=FaultSettings(delay_seconds=5), timeout_seconds=3)

        self.assertEqual(prepare().matched_request_id, "req-1")
        for changes in ({"target": "order"}, {"url": "http://example.invalid"}, {"delay_seconds": 0}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                prepare(**changes)
        with self.assertRaisesRegex(ActionRejected, "unknown_action"):
            prepare(action="unknown")
        with self.assertRaisesRegex(ActionRejected, "evidence_not_in_investigation"):
            prepare(evidence_ids=[order.evidence_id, other.evidence_id])
        with self.assertRaisesRegex(ActionRejected, "insufficient_payment_timeout_evidence"):
            prepare(evidence_ids=[order.evidence_id, unrelated.evidence_id])
        (store.folder / payment.raw_ref).write_bytes(b"{}")
        with self.assertRaisesRegex(ActionRejected, "evidence_integrity_failed"):
            prepare()


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, WAR_ROOM_MODE="lab-primary",
                                     WAR_ROOM_ACTOR="operator", WAR_ROOM_TOKEN="test-only"))
        self.current = FaultSettings(delay_seconds=5)
        self.report = {"passed": True}
        self.target = Mock(timeout_seconds=3.0)
        self.target.read_faults = AsyncMock(side_effect=lambda: self.current)
        self.target.restore_delay = AsyncMock(side_effect=self.restore)
        self.target.post_check = AsyncMock(return_value=self.report)
        self.enterContext(patch.object(api.PrimaryLab, "from_compose", return_value=self.target))
        self.enterContext(patch.object(api, "InvestigationService", side_effect=self.investigations))
        self.enterContext(patch.object(graph, "open_mcp_client", return_value=self.mcp()))
        self.enterContext(patch.object(graph, "call_evidence", side_effect=self.evidence))
        self.worker = self.enterContext(patch.object(verification, "run_verifier", return_value={
            "environment": verification.VERIFY_PROJECT, "stage": "completed", "passed": True,
        }))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test",
            headers={"X-War-Room-Token": "test-only"},
        ))

    def investigations(self):
        service = InvestigationService(self.root)

        async def start(incident_id, key):
            store = EvidenceStore(service.investigation_dir)
            job = dict(investigation_id=store.investigation_id, status="completed", report_available=True)
            service.jobs[store.investigation_id] = job
            return job

        service.start = start
        return service

    @asynccontextmanager
    async def mcp(self):
        yield None

    async def evidence(self, client, name, args, *, incident, store):
        self.assertEqual(name, "query_logs")
        return save_log(store, args["service_name"])

    async def restore(self, seconds):
        self.assertEqual(seconds, self.current.delay_seconds)
        self.current = FaultSettings()
        return {"status_code": 200, "body": self.current.model_dump()}

    @asynccontextmanager
    async def server(self):
        async with api.app.router.lifespan_context(api.app):
            self.service = api.app.state.recovery
            self.store = self.service.store
            self.assertTrue(self.store.db_path.is_relative_to(self.root))
            yield

    async def create(self):
        response = await self.client.post("/incidents", json=incident().model_dump(mode="json"))
        path = "/incidents/" + response.raise_for_status().json()["incident_id"] + "/remediations"
        key = {"request_key": str(uuid4())}
        job = (await self.client.post(path, json=key)).raise_for_status().json()
        self.rid = job["remediation_id"]
        again = await self.client.post(path, json=key)
        self.assertEqual(again.json()["remediation_id"], self.rid)
        self.path = "/remediations/" + self.rid
        result = await self.detail()
        self.assertFalse(result["background_running"])
        self.assertIsNone(result["execution"])
        self.target.restore_delay.assert_not_awaited()
        return result

    async def detail(self):
        await self.service.close()  # 等待本次后台运行段结束
        return (await self.client.get(self.path)).raise_for_status().json()

    async def pending(self):
        detail = await self.create()
        self.assertEqual(detail["status"], "waiting_approval", detail)
        self.assertEqual(detail["next_nodes"], ["wait_for_approval"])
        request = detail["pending_approval"]
        self.body = {k: request[k] for k in ("action_id", "plan_digest", "verification_id")}

    async def decide(self, decision="approve", **changes):
        return await self.client.post(self.path + "/approval",
                                      json={**self.body, "decision": decision, **changes})

    async def test_default_keeps_investigation_only(self):
        os.environ.pop("WAR_ROOM_MODE")
        async with api.app.router.lifespan_context(api.app):
            api.PrimaryLab.from_compose.assert_not_called()
            self.assertFalse((self.root / "recovery").exists())
            self.assertEqual((await self.client.get("/health")).status_code, 200)
            response = await self.client.get("/remediations/rem_test")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["detail"], "RECOVERY_DISABLED")
            with self.assertRaisesRegex(RuntimeError, "lab-primary"):
                await acceptance.prepare(self.client, self.target, {})
            self.target.read_faults.assert_not_awaited()

    async def test_invalid_mode_never_starts_execution(self):
        os.environ["WAR_ROOM_MODE"] = "demo"
        with self.assertRaisesRegex(ValueError, "WAR_ROOM_MODE"):
            async with api.app.router.lifespan_context(api.app):
                self.fail("unexpected startup")
        api.PrimaryLab.from_compose.assert_not_called()

    async def test_recovery_preflight(self):
        async with self.server():
            probe = await self.client.get("/recovery/status")
            self.assertEqual(probe.raise_for_status().json(), {"mode": "lab-primary"})
            denied = await self.client.get("/recovery/status", headers={"X-War-Room-Token": "wrong"})
            self.assertEqual(denied.status_code, 401)
            self.assertTrue(verification.VERIFY_COMPOSE.is_file())

    async def test_live_restart_and_concurrent_approval(self):
        async with self.server():
            await self.pending()
        async with self.server():
            self.assertEqual((await self.detail())["status"], "waiting_approval")
            for key, value in (("verification_id", "ver_" + "0"*32), ("plan_digest", "0"*64)):
                self.assertEqual((await self.decide(**{key: value})).status_code, 409)
            self.assertEqual((await self.decide(approved_by="other")).status_code, 422)
            self.assertEqual((await self.client.get(self.path, headers={"X-War-Room-Token": "bad"})).status_code, 401)
            a, b = await asyncio.gather(self.decide(), self.decide())
            self.assertEqual((a.status_code, b.status_code), (202, 202))
            self.assertEqual(a.json(), b.json())
            self.assertEqual(a.json()["approved_by"], "operator")
            self.assertEqual((await self.decide("reject")).status_code, 409)
            detail = await self.detail()
            self.assertEqual(detail["status"], "completed", detail)
            self.assertEqual([e["event"] for e in detail["execution_events"]],
                             ["claimed", "dispatching", "confirmed", "checking", "completed"])
            self.assertFalse(self.store.claim_execution(self.store.get_plan(self.rid), a.json(), {}))
        async with self.server():
            self.assertEqual((await self.decide()).json(), a.json())
            self.assertEqual((await self.detail())["status"], "completed")
        self.target.restore_delay.assert_awaited_once_with(5)
        self.target.post_check.assert_awaited_once()
        self.worker.assert_called_once()

    async def test_rejected(self):
        async with self.server():
            await self.pending()
            (await self.decide("reject")).raise_for_status()
            self.assertEqual((await self.detail())["status"], "rejected")
            self.target.restore_delay.assert_not_awaited()

    async def test_resume_after_approval_commit(self):
        async with self.server():
            await self.pending()
            with patch.object(self.service, "_schedule"):
                (await self.decide()).raise_for_status()
            self.assertEqual((await self.detail())["status"], "resuming")
        async with self.server():
            self.assertEqual((await self.detail())["status"], "completed")
        self.target.restore_delay.assert_awaited_once()

    async def test_crash_after_put_before_checkpoint(self):
        # 只在子进程中强制退出，防止正常异常处理把任务提前转为 needs_review。
        child = """
import asyncio, os, sys
from pathlib import Path
from agent.tests.test_recovery import RecoveryTests

async def main():
    case = RecoveryTests()
    await case.asyncSetUp()
    case.root = Path(sys.argv[1])
    async def interrupted(seconds):
        await case.restore(seconds)
        row = case.store.get_execution(case.rid)
        assert row["status"] == "dispatching"
        (case.root / "written").write_text(case.rid, encoding="ascii")
        os._exit(73)
    case.target.restore_delay.side_effect = interrupted
    async with case.server():
        await case.pending()
        await case.decide()
        await case.detail()
asyncio.run(main())
"""
        proc = await asyncio.to_thread(
            subprocess.run, [sys.executable, "-B", "-c", child, str(self.root)],
            cwd=Path(__file__).resolve().parents[2], timeout=40, capture_output=True,
            env={**os.environ, "TMP": str(self.root), "TEMP": str(self.root), "PYTHONUTF8": "1"},
        )
        self.assertEqual(proc.returncode, 73, proc.stderr.decode(errors="replace"))
        self.rid = (self.root / "written").read_text(encoding="ascii")
        self.path = "/remediations/" + self.rid
        self.current = FaultSettings()
        async with self.server():
            detail = await self.detail()
            self.assertEqual(detail["status"], "completed", detail)
            self.assertEqual(detail["execution_events"][2]["detail"]["reason"],
                             "target_already_at_desired_state")
        self.target.restore_delay.assert_not_awaited()
        self.target.post_check.assert_awaited_once()

    async def test_verification_failure_stops_before_approval(self):
        self.worker.return_value.update(passed=False, stage="baseline", reason="baseline_failed")
        async with self.server():
            task = await self.create()
            self.assertEqual(task["status"], "verification_failed")
            self.assertIsNone(task["pending_approval"])

    async def test_target_changed(self):
        async with self.server():
            await self.pending()
            self.current = FaultSettings(delay_seconds=4)
            (await self.decide()).raise_for_status()
            self.assertEqual((await self.detail())["stop_reason"], "target_state_conflict")
            self.target.restore_delay.assert_not_awaited()

    async def test_timeout_without_confirmed_write(self):
        self.target.restore_delay.side_effect = httpx.ReadTimeout("unknown")
        async with self.server():
            await self.pending()
            (await self.decide()).raise_for_status()
            self.assertEqual((await self.detail())["stop_reason"], "execution_result_uncertain")
            self.target.restore_delay.assert_awaited_once()
            self.target.post_check.assert_not_awaited()

    async def test_post_check_failure(self):
        self.report.update(passed=False, status_counts={"503": 6})
        async with self.server():
            await self.pending()
            (await self.decide()).raise_for_status()
            task = await self.detail()
            self.assertEqual(task["status"], "needs_review")
            self.assertEqual(task["execution"]["post_check"], self.report)
            self.target.restore_delay.assert_awaited_once()

    async def test_acceptance_requires_reviewed_digest(self):
        async with self.server():
            await self.pending()
            task = await self.detail()
            audit = dict(remediation_id=self.rid, binding=acceptance.binding(task),
                         fault_start=START.isoformat())
            with self.assertRaises(RuntimeError):
                await acceptance.finish(self.client, self.target, audit, "approve", "wrong")
            self.assertIsNone(self.store.get_approval(self.rid))
            with patch.object(acceptance, "compose") as logs:
                logs.return_value.stdout = '{"event":"payment_delay_restored"}\n'
                await acceptance.finish(self.client, self.target, audit, "approve",
                                        self.body["plan_digest"])
            self.assertEqual(len(audit["writes"]), 1)
            self.target.restore_delay.assert_awaited_once()
