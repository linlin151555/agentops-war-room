import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import httpx
from langchain_openai import ChatOpenAI
from langchain_core.messages import AIMessage, HumanMessage

from agent.investigation.model import report_options
from agent.investigation.trajectory import InvestigationTrace, invoke_model, read_events
from agent.storage import EvidenceStore


class ModelTimingTests(unittest.IsolatedAsyncioTestCase):
    @patch("agent.investigation.model.MODEL_NAME", "glm-5.4")
    async def test_effort_is_per_call_even_for_shared_multi_model(self):
        store = EvidenceStore(Path(self.enterContext(TemporaryDirectory())))
        trace = InvestigationTrace(store, "multi", "mcp")
        model = AsyncMock()
        model.ainvoke.return_value = AIMessage(content="ok")
        with patch.dict(os.environ, AGENT_REASONING_EFFORT=""):
            for role in ("investigator", "metrics", "logs_traces", "report"):
                await invoke_model(model, [], trace=trace, role=role)
            os.environ["AGENT_REASONING_EFFORT"] = "max"
            for role in ("metrics", "report"):
                await invoke_model(model, [], trace=trace, role=role)
        expected = ["low", "low", "low", "low", "max", "max"]
        calls = model.ainvoke.await_args_list
        self.assertEqual([c.kwargs["reasoning_effort"] for c in calls], expected)
        self.assertEqual([e["reasoning_effort"] for e in read_events(store.folder)
                          if e["event"] == "model_result"], expected)
        self.assertEqual([i for i, c in enumerate(calls) if "response_format" in c.kwargs], [3, 5])

    @patch("agent.investigation.model.MODEL_NAME", "glm-5.4")
    @patch("agent.investigation.model.MODEL_PROVIDER", "openai")
    async def test_report_json_mode_reaches_chat_endpoint_and_keeps_raw_reply(self):
        def respond(request):
            payload = json.loads(request.content)
            self.assertEqual(payload["response_format"], {"type": "json_object"})
            self.assertNotIn("tools", payload)
            return httpx.Response(200, json={
                "id": "mock", "model": "glm-5.4", "created": 1, "object": "chat.completion",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": '{"unexpected":true}'}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15},
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            model = ChatOpenAI(model="glm-5.4", api_key="mock", base_url="https://example.invalid/v4",
                               http_async_client=client, max_retries=0)
            reply = await invoke_model(model, [HumanMessage(content="JSON")], role="report")
        self.assertEqual(reply.text, '{"unexpected":true}')
        self.assertEqual(reply.usage_metadata["output_tokens"], 4)
        with patch("agent.investigation.model.MODEL_NAME", "other"):
            self.assertNotIn("response_format", report_options())

    async def test_trace_keeps_size_on_timeout_without_message_content(self):
        store = EvidenceStore(Path(self.enterContext(TemporaryDirectory())))
        trace = InvestigationTrace(store, "single", "direct")
        model = AsyncMock()
        error = TimeoutError("private")
        error.__cause__ = ConnectionError("private")
        model.ainvoke.side_effect = [
            AIMessage(content="ok", response_metadata={"finish_reason": "stop"},
                      usage_metadata=dict(input_tokens=4, output_tokens=6, total_tokens=10,
                                          output_token_details={"reasoning": 3})),
            error,
        ]
        messages = [HumanMessage(content="订单")]
        await invoke_model(model, messages, trace=trace, role="investigator")
        with self.assertRaises(TimeoutError):
            await invoke_model(model, messages, trace=trace, role="report")
        events = read_events(store.folder)
        ok, failed = [e for e in events if e["event"] == "model_result"]
        self.assertEqual((ok["reasoning_tokens"], ok["finish_reason"]), (3, "stop"))
        self.assertEqual((failed["role"], failed["input_bytes"]), ("report", 6))
        self.assertEqual(failed["causes"], ["ConnectionError"])
        self.assertIsNone(failed["output_tokens"])
        self.assertNotIn("private", str(events))
        self.assertNotIn("订单", str(events))
