"""临时目录模拟 RAG 采集，不调用 Ollama 或聊天模型。"""
import asyncio
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from agent.storage import json_bytes
from evaluation import rag_score as api, run_rag as runner


class RagRunnerTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.jobs = list(runner.tasks(api.read(runner.QUESTIONS)))
        self.evaluate = self.enterContext(patch.object(api, "evaluate"))

    def test_interrupted_question_is_not_requested_twice(self):
        path = self.root / "progress.json"
        self.evaluate.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            asyncio.run(runner.collect(api, self.jobs[:1], path, {"mode": "ask"}))
        result = asyncio.run(runner.collect(api, self.jobs[:1], path, {"mode": "ask"}))
        self.assertEqual(result["cases"][0]["error"], "Interrupted")
        self.assertEqual(self.evaluate.await_count, 1)
        with self.assertRaises(ValueError):
            asyncio.run(runner.collect(api, self.jobs[:1], path, {"mode": "search"}))

    def test_export_and_reuse(self):
        self.enterContext(patch.object(runner, "ROOT", self.root))
        self.enterContext(patch.object(runner, "ollama", return_value=nullcontext()))
        self.enterContext(patch("agent.investigation.model.build_model"))
        self.enterContext(patch("agent.knowledge.embeddings.embed_texts", return_value=[[1.0]]))
        self.enterContext(patch("agent.knowledge.index.INDEX_PATH", runner.QUESTIONS))
        self.enterContext(patch("agent.config.MODEL_MAX_RETRIES", 0))
        dev = self.root / "old.json"
        api.save(dev, dict(mode="ask", cases=[dict(kind="outside", query="q", status="no_hits",
                                                  hits=[], answers=[]) for _ in range(15)]))
        self.enterContext(patch.object(runner, "DEV", dev))
        items = [SimpleNamespace(chunk=SimpleNamespace(doc_id=d, section=s)) for _, _, d, s in self.jobs]
        self.enterContext(patch.object(api, "load_index", return_value=SimpleNamespace(
            items=items, embedding_model="local", model_digest="abc", dimension=1)))
        self.evaluate.side_effect = [dict(kind=k, query=q, status="no_hits", hits=[], answers=[])
                                     for k, q, _, _ in self.jobs]
        args = SimpleNamespace(batch="test", check=False, execute=True)
        out = self.root / "test/rag"
        out.mkdir(parents=True)
        runner.run(api, args)
        label = out / "hold-labels.json"
        data = api.read(label)
        data["labels"][0]["reason"] = "保留复核记录"
        label.write_bytes(json_bytes(data))
        runner.run(api, args)
        self.assertEqual(api.read(label), data)
        self.assertEqual(self.evaluate.await_count, 8)
        self.assertTrue((out / "dev-initial.json").exists())
        self.assertEqual(api.read(out / "hold-initial.json")["refusal"]["n"], 2)
