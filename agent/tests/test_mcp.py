import json
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from mcp import Client

from agent.mcp_client import call_evidence, open_mcp_client
from agent.mcp_server import build_server
from agent.storage import EvidenceStore
from agent.tests.fixtures import END, START, TRACE_ID, incident, log_payload, metric_payload
from app.observability.queries import EvidenceClient


class MCPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.store = EvidenceStore(self.directory)
        self.incident = incident()
        self.server = build_server(self.store, START, END)

    def install_backend(self, handler):
        self.enterContext(patch(
            "agent.mcp_server.EvidenceClient",
            side_effect=lambda: EvidenceClient(transport=httpx.MockTransport(handler)),
        ))

    async def test_allowlist_and_invalid_arguments_stop_before_backend(self):
        requests = []

        def backend(request):
            requests.append(request)
            return httpx.Response(200, json=metric_payload("1"))

        self.install_backend(backend)
        async with Client(self.server) as client:
            listed = await client.list_tools()
            self.assertEqual({tool.name for tool in listed.tools},
                             {"query_metrics", "query_logs", "search_traces", "get_trace"})
            self.assertIsNone(listed.next_cursor)
            for tool in listed.tools:
                self.assertTrue({"start", "end"}.isdisjoint(tool.input_schema.get("properties", {})))

            for name, arguments in (
                ("query_metrics", {"service_name": "order", "metric": "unknown"}),
                ("query_logs", {"service_name": "order", "limit": True}),
                ("query_logs", {"service_name": "order", "limit": 200}),
                ("query_logs", {"service_name": "order", "event": "faults_changed"}),
                ("get_trace", {"trace_id": TRACE_ID}),
            ):
                with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, name):
                    await call_evidence(client, name, arguments, incident=self.incident, store=self.store)
        self.assertEqual(requests, [])
        self.assertEqual(json.loads(self.store.index_path.read_bytes()), {})

    async def test_stdio_reopens_the_custom_archive_directory(self):
        async with open_mcp_client(self.incident, self.store) as client:
            listed = await client.list_tools()
        self.assertEqual(len(listed.tools), 4)

    async def test_pool_log_keeps_capacity_and_wait_threshold(self):
        fields = {"pool_size": 2, "max_overflow": 0, "pool_timeout_seconds": 0.5}
        payload = log_payload({
            "event": "db_pool_wait_timeout", "delay_seconds": 4, **fields,
        })
        self.install_backend(lambda _: httpx.Response(200, json=payload))
        async with Client(self.server) as client:
            record = await call_evidence(client, "query_logs", {"service_name": "payment"},
                                         incident=self.incident, store=self.store)
        row = record.observations["logs"][0]
        self.assertEqual({key: row[key] for key in fields}, fields)
        self.assertNotIn("delay_seconds", row)

    async def test_backend_failure_is_a_tool_error(self):
        self.install_backend(lambda _: httpx.Response(503))
        async with Client(self.server) as client:
            with self.assertRaisesRegex(RuntimeError, "query_metrics"):
                await call_evidence(client, "query_metrics", {"service_name": "order"},
                                    incident=self.incident, store=self.store)
        self.assertEqual(json.loads(self.store.index_path.read_bytes()), {})

    async def test_result_must_match_investigation_and_window(self):
        self.install_backend(lambda _: httpx.Response(200, json=metric_payload("1")))
        other = EvidenceStore(self.directory)
        shifted = self.incident.model_copy(update={"start": START + timedelta(seconds=10)})
        async with Client(self.server) as client:
            with self.assertRaisesRegex(ValueError, "不属于本次调查"):
                await call_evidence(client, "query_metrics", {"service_name": "order"},
                                    incident=self.incident, store=other)
            with self.assertRaisesRegex(ValueError, "时间窗"):
                await call_evidence(client, "query_metrics", {"service_name": "order"},
                                    incident=shifted, store=self.store)
        self.assertEqual(json.loads(other.index_path.read_bytes()), {})

    async def test_closed_client_fails_instead_of_returning_empty(self):
        async with Client(self.server) as client:
            await client.list_tools()
        with self.assertRaises(RuntimeError):
            await call_evidence(client, "query_metrics", {"service_name": "order"},
                                incident=self.incident, store=self.store)
