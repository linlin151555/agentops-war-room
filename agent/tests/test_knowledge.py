"""用固定向量和模拟聊天响应测试知识链路，不访问模型服务。"""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import httpx
from langchain_core.messages import AIMessage

from agent.api import app
from agent.knowledge import index, search
from agent.knowledge.embeddings import EmbeddingError
from agent.knowledge.schemas import KnowledgeChunk, SearchHit, SearchResult
from agent.scripts.evaluate_week07 import evaluate, summarize


class IndexTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        books = root / "books"
        books.mkdir()
        self.book = books / "test.md"
        self.book.write_text("# 支付\n\n版本：1.0\n来源：实验\n\n## 超时\n\n查日志\n\n## 拒付\n\n看业务码",
                             encoding="utf-8")
        self.enterContext(patch.multiple(index, PROJECT_ROOT=root, RUNBOOK_DIR=books,
                                         INDEX_DIR=root / "out", INDEX_PATH=root / "out/index.json"))
        self.digest = self.enterContext(patch.object(index, "get_model_digest", return_value="v1"))
        self.embed = self.enterContext(patch.object(index, "embed_texts", return_value=[[0., 1.], [1., 0.]]))

    def test_missing_changed_corrupt_and_model_mismatch(self):
        with self.assertRaises(index.KnowledgeIndexError):
            index.load_index()
        index.build_index()
        self.assertEqual([i.chunk.section for i in index.load_index().items], ["超时", "拒付"])
        self.digest.return_value = "v2"
        with self.assertRaises(index.KnowledgeIndexError):
            index.load_index()
        self.digest.return_value = "v1"
        self.book.write_text(self.book.read_text(encoding="utf-8") + "有变化", encoding="utf-8")
        with self.assertRaises(index.KnowledgeIndexError):
            index.load_index()
        index.INDEX_PATH.write_bytes(b"{")
        with self.assertRaises(index.KnowledgeIndexError):
            index.load_index()

    def test_failed_rebuild_preserves_old_index(self):
        index.build_index()
        original = index.INDEX_PATH.read_bytes()
        self.embed.side_effect = EmbeddingError("offline")
        with self.assertRaises(EmbeddingError):
            index.build_index()
        self.assertEqual(index.INDEX_PATH.read_bytes(), original)

    def test_ranking_threshold_deduplication_and_dimension(self):
        snapshot = index.build_index()
        snapshot.items.append(snapshot.items[1].model_copy(deep=True))
        with patch.object(search, "load_index", return_value=snapshot), \
                patch.object(search, "embed_query", return_value=[1., 0.]) as embed:
            hits = search.search_runbooks("拒付", min_score=0).hits
            self.assertEqual([h.chunk.section for h in hits], ["拒付", "超时"])
            self.assertEqual(search.search_runbooks("拒付", top_k=1, min_score=0).hits, hits[:1])
            embed.return_value = [-1., 0.]
            self.assertEqual(search.search_runbooks("库外", min_score=0.5).hits, [])
            embed.return_value = [1.]
            with self.assertRaises(index.KnowledgeIndexError):
                search.search_runbooks("维度")


class KnowledgeApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ))
        chunk = KnowledgeChunk(chunk_id="pay-1", doc_id="pay", version="1",
                               title="支付", section="超时", source_path="pay.md",
                               references="实验", text="检查日志", content_hash="a" * 64)
        self.result = SearchResult(query="超时", hits=[SearchHit(score=0.8, chunk=chunk)])
        self.retrieve = self.enterContext(patch("agent.knowledge.rag.search_runbooks",
                                                return_value=self.result))
        self.model = self.enterContext(patch("agent.knowledge.rag.build_model"))
        self.invoke = self.model.return_value.ainvoke = AsyncMock()
        self.body = {"query": " 超时 ", "top_k": 2}

    async def ask(self, expected):
        response = await self.client.post("/knowledge/ask", json=self.body)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], expected)
        self.assertEqual(data["hits"], self.result.model_dump()["hits"])
        if expected != "answered":
            self.assertEqual(data["answers"], [])
        return data

    async def test_search_and_empty_ask_skip_chat(self):
        with patch("agent.api.search_runbooks", return_value=self.result) as lookup:
            response = await self.client.post("/knowledge/search", json=self.body)
            lookup.assert_called_once_with("超时", 2)
            self.assertEqual(response.json(), self.result.model_dump())
        self.result.hits.clear()
        await self.ask("no_hits")
        self.model.assert_not_called()

    async def test_valid_citation_and_insufficient_context(self):
        answer = {"text": "检查日志", "chunk_ids": ["pay-1"]}
        self.invoke.return_value = AIMessage(content=json.dumps({"answers": [answer]}))
        self.assertEqual((await self.ask("answered"))["answers"], [answer])
        self.invoke.return_value = AIMessage(content='{"answers":[]}')
        await self.ask("insufficient_knowledge")

    async def test_ask_report_separates_refusal_from_fallback(self):
        self.invoke.return_value = AIMessage(content='{"answers":[{"text":"检查日志","chunk_ids":["pay-1"]}]}')
        known = await evaluate("direct", "超时", "pay", "超时", True)
        self.assertTrue(known["answers"][0]["ids_valid"])
        self.assertIsNone(known["answers"][0]["supported_by_source"])
        self.invoke.side_effect = TimeoutError()
        failed = await evaluate("outside", "库外", None, None, True)
        self.result.hits.clear()
        empty = await evaluate("outside", "其他", None, None, True)
        stats = summarize([known, failed, empty])
        self.assertEqual(stats["correct_refusal"], 1)
        self.assertEqual(stats["fallback"], 1)
        self.assertEqual(stats["answered_known"], 1)

    async def test_invalid_citations_malformed_json_and_timeout_keep_sources(self):
        for ids in [[], ["pay-1", "pay-1"], ["pay-1", "invented"]]:
            with self.subTest(ids=ids):
                self.invoke.return_value = AIMessage(content=json.dumps({
                    "answers": [{"text": "无效", "chunk_ids": ids}]
                }))
                await self.ask("fallback")
        self.invoke.return_value = AIMessage(content="not json")
        await self.ask("fallback")
        self.invoke.side_effect = TimeoutError()
        await self.ask("fallback")

    async def test_validation_and_service_errors(self):
        with patch("agent.api.search_runbooks") as lookup:
            for path, mock in [("/knowledge/search", lookup), ("/knowledge/ask", self.retrieve)]:
                for changes in [{"query": " "}, {"query": "问"*501}, {"top_k": 0},
                                {"top_k": 11}, {"top_k": "2"}]:
                    response = await self.client.post(path, json=self.body | changes)
                    self.assertEqual(response.status_code, 422)
                mock.assert_not_called()
                for error, code in [(index.KnowledgeIndexError, "KNOWLEDGE_INDEX_UNAVAILABLE"),
                                    (EmbeddingError, "EMBEDDING_UNAVAILABLE")]:
                    mock.side_effect = error("offline")
                    response = await self.client.post(path, json=self.body)
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.json()["detail"], code)
