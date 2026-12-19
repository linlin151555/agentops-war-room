import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import httpx
from anyio import current_time
from langchain_core.messages import AIMessage

from agent.investigation import graph, multi_graph, workflow
from agent.api import app
from agent.investigation.experts import InvestigationTools
from agent.investigation.service import InvestigationService
from agent.storage import EvidenceStore, json_bytes, write_atomic
from agent.tests.fixtures import END, START, draft, incident, metric_payload


class ServiceApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict("os.environ", {
            "AGENT_WORKFLOW": "single", "AGENT_TOOL_TRANSPORT": "direct",
        }))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.service = InvestigationService(self.root)
        with patch("agent.api.InvestigationService", return_value=self.service):
            await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://warroom.test",
        ))

    async def create_incident(self):
        response = await self.client.post("/incidents", json=incident().model_dump(mode="json"))
        self.assertEqual(response.status_code, 201)
        return response.json()["incident_id"]

    async def start_investigation(self, incident_id, key):
        return await self.client.post(
            f"/incidents/{incident_id}/investigations", json={"request_key": key},
        )

    async def test_end_to_end_api_and_idempotent_start(self):
        release = asyncio.Event()

        async def scripted_investigation(incident, *, store, persist_report, trace):
            self.assertFalse(persist_report)
            self.assertIs(trace.store, store)
            await release.wait()
            record = store.save(
                source="prometheus", kind="metrics", service="order", start=START, end=END,
                query={"metric": "up"}, payload=metric_payload("1"), summary="采样",
                observations={"sample_count": 1}, quality="observed",
            )
            return store, {
                "incident": incident,
                "evidence": {record.evidence_id: record},
                "report_draft": json.dumps(draft(record.evidence_id)),
                "model_rounds": 1,
                "tool_attempts": 1,
                "tool_errors": [],
            }

        first, another = await self.create_incident(), await self.create_incident()
        request_key = str(uuid4())
        with patch("agent.investigation.service.run_investigation", scripted_investigation):
            response = await self.start_investigation(first, request_key)
            self.assertEqual(response.status_code, 202)
            job_id = response.json()["investigation_id"]
            task = self.service.task
            self.assertIsNotNone(task)
            url = f"/investigations/{job_id}"
            self.assertEqual((await self.client.get(url + "/report")).status_code, 409)

            repeated = await self.start_investigation(first, request_key)
            self.assertEqual(repeated.status_code, 202)
            self.assertEqual(repeated.json()["investigation_id"], job_id)
            conflict = await self.start_investigation(another, request_key)
            self.assertEqual(conflict.status_code, 409)
            self.assertEqual(conflict.json()["detail"], "REQUEST_KEY_CONFLICT")
            busy = await self.start_investigation(first, str(uuid4()))
            self.assertEqual(busy.status_code, 409)
            self.assertEqual(busy.json()["detail"], "INVESTIGATION_BUSY")

            release.set()
            await asyncio.wait_for(task, timeout=3)

        self.assertIsNone(self.service.task)
        self.assertEqual(len(self.service.jobs), 1)
        status = (await self.client.get(url)).json()
        self.assertEqual(status["status"], "completed")
        self.assertEqual((status["workflow"], status["transport"]), ("single", "direct"))
        self.assertTrue(status["report_available"])
        self.assertEqual(status["tool_attempts"], 1)
        evidence = (await self.client.get(url + "/evidence")).json()
        report = (await self.client.get(url + "/report")).json()
        self.assertEqual(report["report_status"], "validated")
        self.assertEqual(set(report["evidence_links"]), set(evidence))
        markdown = await self.client.get(url + "/report", params={"format": "markdown"})
        self.assertEqual(markdown.status_code, 200)
        self.assertIn("text/markdown", markdown.headers["content-type"])
        self.assertIn(next(iter(evidence)), markdown.text)

    async def test_bad_ids_and_invalid_request(self):
        response = await self.start_investigation("inc_missing", str(uuid4()))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "INCIDENT_NOT_FOUND")
        for suffix in ("", "/evidence", "/report"):
            with self.subTest(suffix=suffix):
                response = await self.client.get("/investigations/inv_missing" + suffix)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json()["detail"], "INVESTIGATION_NOT_FOUND")
        response = await self.start_investigation(await self.create_incident(), "not-a-uuid")
        self.assertEqual(response.status_code, 422)

    async def test_investigation_error_reaches_terminal_state(self):
        async def failing_investigation(*args, **kwargs):
            raise RuntimeError("fake failure")

        incident_id = await self.create_incident()
        with patch("agent.investigation.service.run_investigation", failing_investigation):
            with self.assertLogs("agent.investigation.service", level="ERROR") as logs:
                begun = await self.start_investigation(incident_id, str(uuid4()))
                await asyncio.wait_for(self.service.task, timeout=3)
        job_id = begun.json()["investigation_id"]
        self.assertIn(job_id, logs.output[0])
        status = (await self.client.get(f"/investigations/{job_id}")).json()
        self.assertEqual((status["status"], status["stop_reason"]), ("failed", "execution_error"))
        self.assertFalse(status["report_available"])
        self.assertIsNone(self.service.task)

    async def test_report_model_failure_preserves_evidence_and_counts(self):
        decision = AsyncMock()
        decision.ainvoke.side_effect = [
            AIMessage(content="", tool_calls=[{"name": "query_metrics", "id": "metric", "args": {}}]),
            AIMessage(content="采证结束"),
        ]
        report_model = AsyncMock()
        report_model.ainvoke.side_effect = RuntimeError("report provider unavailable")
        incident_id = await self.create_incident()

        with patch.dict("os.environ", {"AGENT_TOOL_TRANSPORT": "direct"}), patch.dict(
            graph.TOOL_REGISTRY, {"query_metrics": lambda service_name, start, end: metric_payload("1")},
        ), patch.object(graph, "build_agent_model", return_value=decision), patch.object(
            graph, "build_model", return_value=report_model,
        ), self.assertLogs("agent.investigation.graph", level="WARNING"):
            begun = await self.start_investigation(incident_id, str(uuid4()))
            await asyncio.wait_for(self.service.task, timeout=3)

        url = f"/investigations/{begun.json()['investigation_id']}"
        status = (await self.client.get(url)).json()
        self.assertEqual((status["status"], status["stop_reason"]), ("failed", "report_model_failed"))
        self.assertEqual((status["model_rounds"], status["tool_attempts"]), (2, 1))
        self.assertTrue(status["report_available"])
        evidence = (await self.client.get(url + "/evidence")).json()
        report = (await self.client.get(url + "/report")).json()
        self.assertEqual(report["report_status"], "fallback")
        self.assertEqual(report["conclusion"], "insufficient_evidence")
        self.assertEqual(set(report["evidence_links"]), set(evidence))
        markdown = await self.client.get(url + "/report", params={"format": "markdown"})
        self.assertEqual(markdown.status_code, 200)
        self.assertIn(next(iter(evidence)), markdown.text)

    async def test_deadline_keeps_started_counts_after_evidence_was_saved(self):
        decision = AsyncMock()
        report_model = AsyncMock()

        async def decide(messages, *, reasoning_effort=None):
            if decision.ainvoke.await_count == 1:
                return AIMessage(content="", tool_calls=[
                    {"name": "query_metrics", "id": "metric", "args": {}},
                ])
            self.service.cancel_scope.deadline = current_time()
            await asyncio.Event().wait()

        decision.ainvoke.side_effect = decide
        incident_id = await self.create_incident()
        with patch.dict("os.environ", {"AGENT_TOOL_TRANSPORT": "direct"}), patch.dict(
            graph.TOOL_REGISTRY, {"query_metrics": lambda service_name, start, end: metric_payload("1")},
        ), patch.object(graph, "build_agent_model", return_value=decision), patch.object(
            graph, "build_model", return_value=report_model,
        ):
            begun = await self.start_investigation(incident_id, str(uuid4()))
            await asyncio.wait_for(self.service.task, timeout=3)

        url = f"/investigations/{begun.json()['investigation_id']}"
        status = (await self.client.get(url)).json()
        self.assertEqual((status["status"], status["stop_reason"]), ("timed_out", "deadline_exceeded"))
        self.assertEqual((status["model_rounds"], status["tool_attempts"]), (2, 1))
        self.assertFalse(status["report_available"])
        self.assertEqual(len((await self.client.get(url + "/evidence")).json()), 1)
        report_model.ainvoke.assert_not_awaited()

    async def test_restart_marks_previously_running_job_failed(self):
        store = EvidenceStore(self.service.investigation_dir)
        job_id = store.investigation_id
        request_key = str(uuid4())
        path = store.folder / "investigation.json"
        write_atomic(path, json_bytes({
            "investigation_id": job_id,
            "request_key": request_key,
            "status": "running",
            "report_available": False,
        }))
        restarted = InvestigationService(self.root)
        self.assertEqual(restarted.requests[request_key], job_id)
        archived = json.loads(path.read_bytes())
        self.assertEqual((archived["status"], archived["stop_reason"]), ("failed", "server_restarted"))

    async def test_multi_rejects_direct_transport(self):
        with patch.dict("os.environ", {"AGENT_WORKFLOW": "multi"}):
            response = await self.start_investigation(await self.create_incident(), str(uuid4()))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.service.jobs, {})

    async def test_multi_deadline_and_shutdown_preserve_completed_evidence(self):
        incident_id = await self.create_incident()
        for stop, terminal in (
            ("deadline", ("timed_out", "deadline_exceeded")),
            ("shutdown", ("failed", "server_shutdown")),
        ):
            with self.subTest(stop=stop):
                metrics_saved = asyncio.Event()
                logs_waiting = asyncio.Event()
                model = Mock(ainvoke=AsyncMock())
                model.bind_tools.return_value.ainvoke = AsyncMock(
                    return_value=AIMessage(content="", tool_calls=[
                        {"name": "query_metrics", "id": "metric", "args": {"metric": "up"}},
                    ]),
                )

                @asynccontextmanager
                async def open_session(event, store):
                    yield object()

                async def query(tools, name, arguments):
                    if name == "query_metrics":
                        record = tools.store.save(
                            source="prometheus", kind="metrics", service="order",
                            start=START, end=END, query={"metric": "up"},
                            payload=metric_payload("1"), summary="采样", observations={},
                            quality="observed",
                        )
                        metrics_saved.set()
                        return record
                    self.assertEqual(name, "query_logs")
                    await metrics_saved.wait()
                    logs_waiting.set()
                    if stop == "deadline":
                        self.service.cancel_scope.deadline = current_time()
                    await asyncio.Event().wait()

                with (
                    patch.dict("os.environ", {"AGENT_WORKFLOW": "multi", "AGENT_TOOL_TRANSPORT": "mcp"}),
                    patch.object(workflow, "build_model", return_value=model),
                    patch.object(multi_graph, "open_mcp_client", open_session),
                    patch.object(InvestigationTools, "call", query),
                ):
                    begun = await self.start_investigation(incident_id, str(uuid4()))
                    self.assertEqual(begun.status_code, 202)
                    task = self.service.task
                    await asyncio.wait_for(logs_waiting.wait(), timeout=3)
                    if stop == "shutdown":
                        await self.service.close()
                    await asyncio.wait_for(task, timeout=3)

                job_id = begun.json()["investigation_id"]
                url = f"/investigations/{job_id}"
                status = (await self.client.get(url)).json()
                self.assertEqual((status["status"], status["stop_reason"]), terminal)
                self.assertEqual((status["workflow"], status["transport"]), ("multi", "mcp"))
                self.assertEqual((status["model_calls"], status["tool_attempts"]), (1, 2))
                self.assertFalse(status["report_available"])
                self.assertEqual(len((await self.client.get(url + "/evidence")).json()), 1)
                self.assertEqual((await self.client.get(url + "/report")).status_code, 409)
                model.ainvoke.assert_not_awaited()

                path = self.service.folder_for(job_id) / "events.jsonl"
                events = [json.loads(line) for line in path.read_bytes().splitlines()]
                self.assertEqual(events[-1]["event"], "investigation_finished")
                self.assertEqual(events[-1]["stop_reason"], terminal[1])
                logs = next(event for event in events
                            if event["event"] == "tool_result" and event["tool_name"] == "query_logs")
                self.assertIn(logs["status"], {"cancelled", "interrupted"})
