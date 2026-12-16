"""本地 RAG 评测助手。默认只预览，--check 校验索引，--execute 才请求 GLM。"""
import argparse
import asyncio
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import time

import httpx

BASE = Path(__file__).resolve().parents[1]
ROOT = BASE / "artifacts/evaluation"
DEV = ROOT / "week07/ask-20261215T122034693828Z.json"
QUESTIONS = Path(__file__).with_name("questions.json")
HOST = "127.0.0.1:11439"
URL = "http://" + HOST


@contextmanager
def ollama():
    """只管理自己启动的本机进程，已有服务交给 load_index 核对模型。"""
    with httpx.Client(timeout=2, trust_env=False) as client:
        def online():
            try:
                client.get(URL + "/api/tags").raise_for_status()
                return True
            except (httpx.ConnectError, httpx.ConnectTimeout):
                return False

        if online():
            yield
            return
        models = Path(os.getenv("OLLAMA_MODELS") or r"E:\Ollama\model")
        exe = shutil.which("ollama")
        if not exe or not (models / "manifests").is_dir():
            raise RuntimeError("未找到 Ollama 或本地模型目录，请检查 OLLAMA_MODELS")
        print("启动临时 Ollama", HOST, flush=True)
        proc = subprocess.Popen([exe, "serve"], env={**os.environ, "OLLAMA_MODELS": str(models),
                                "OLLAMA_HOST": HOST, "OLLAMA_NOPRUNE": "1"},
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            for _ in range(60):
                if proc.poll() is not None:
                    raise RuntimeError("Ollama 启动失败，请检查 11439 端口")
                try:
                    started = online()
                except (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError):
                    started = False
                if started:
                    yield
                    return
                time.sleep(0.5)
            raise RuntimeError("Ollama 启动超时")
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)


def tasks(questions):
    for q in questions:
        for kind in (("outside",) if "outside" in q else ("direct", "rewrite")):
            yield kind, q[kind], q.get("doc"), q.get("section")


async def collect(api, jobs, checkpoint, plan):
    from agent.storage import json_bytes, write_atomic

    if checkpoint.exists():
        report = api.read(checkpoint)
        api.require({k: v for k, v in report.items() if k != "cases"} == plan,
                    "配置或题集已变，停止混合评测")
    else:
        report = dict(plan, cases=[])
    rows = report["cases"]
    api.require(len(rows) <= len(jobs), "检查点题数异常")
    for i, (kind, query, doc, section) in enumerate(jobs):
        if i < len(rows):
            api.require((rows[i]["kind"], rows[i]["query"]) == (kind, query), "题目顺序变化")
            print(f"[{i+1}/{len(jobs)}] 保留", rows[i]["status"])
            continue
        # 请求前留痕。中断时保留该题为未确认，避免重复收费和重抽保留题。
        row = dict(kind=kind, query=query, expected_doc=doc, expected_section=section,
                   status="error", error="Interrupted", hits=[], answers=[])
        rows.append(row)
        write_atomic(checkpoint, json_bytes(report))
        try:
            rows[i] = await api.evaluate(kind, query, doc, section, True)
        except Exception as exc:
            row["error"] = type(exc).__name__
        write_atomic(checkpoint, json_bytes(report))
        print(f"[{i+1}/{len(jobs)}] {kind}", rows[i]["status"], rows[i].get("error", ""), flush=True)
    return report


def export(api, out, split, report):
    labels = out / f"{split}-labels.json"
    if not labels.exists():
        api.save(labels, api.annotations(report))
    summary = api.summarize(report, api.read(labels))
    path = out / f"{split}-initial.json"
    if not path.exists():
        api.save(path, summary)
    print(split, "小节命中", summary["section_hit_3"], "拒答", summary["refusal"],
          "错误", summary["errors"], "降级", summary["fallback"], "待核建议", summary["pending"])


def run(api, args):
    from agent.config import MODEL_MAX_RETRIES, MODEL_NAME, MODEL_PROVIDER, MODEL_TIMEOUT_SECONDS
    from agent.investigation.model import build_model
    from agent.knowledge.embeddings import embed_texts
    from agent.knowledge.index import INDEX_PATH

    questions = api.read(QUESTIONS)
    jobs = list(tasks(questions))
    dev = api.read(DEV)
    api.require(dev["mode"] == "ask" and len(dev["cases"]) == 15, "开发集报告不匹配")
    api.require(len(jobs) == 8 and sum(j[0] == "outside" for j in jobs) == 2, "保留题数量异常")
    out = ROOT / args.batch / "rag"
    target = ROOT / "knowledge" / f"holdout-{args.batch}.json"
    checkpoint = out / "progress.json"
    print("复用历史问答 15 题，保留集 6 道库内、2 道库外。", out)
    if target.exists():
        report = api.read(target)
        api.require(report["mode"] == "ask" and report["dataset_hash"] == api.digest(questions)
                    and [(r["kind"], r["query"]) for r in report["cases"]] ==
                    [(j[0], j[1]) for j in jobs], "已有报告与题集不匹配")
        print("已有正式报告，跳过全部模型调用。")
    else:
        done = len(api.read(checkpoint)["cases"]) if checkpoint.exists() else 0
        print(f"已记录 {done}/8，剩余最多 {8-done} 次聊天调用（重试为 0）")
        if not (args.check or args.execute):
            return
        with ollama():
            index = api.load_index()
            available = {(item.chunk.doc_id, item.chunk.section) for item in index.items}
            api.require(all(not doc or (doc, section) in available for _, _, doc, section in jobs),
                        "预期小节在索引中不存在")
            probe = embed_texts(["本地向量服务连通性检查"])
            api.require(len(probe) == 1 and len(probe[0]) == index.dimension, "向量维度不匹配")
            print("索引及向量校验通过", index.embedding_model, len(index.items), "块")
            if not args.execute:
                return
            api.require(MODEL_MAX_RETRIES == 0, "请核实模型重试配置")
            build_model()
            plan = dict(mode="ask", top_k=3, dataset_hash=api.digest(questions),
                        model=index.embedding_model, digest=index.model_digest,
                        min_score=api.KNOWLEDGE_MIN_SCORE, chat_model=MODEL_NAME,
                        provider=MODEL_PROVIDER, timeout_seconds=MODEL_TIMEOUT_SECONDS,
                        index_hash=sha256(INDEX_PATH.read_bytes()).hexdigest())
            report = asyncio.run(collect(api, jobs, checkpoint, plan))
            target.parent.mkdir(parents=True, exist_ok=True)
            api.save(target, report)
    print("保留集报告", target)
    if args.execute:
        export(api, out, "dev", dev)
        export(api, out, "hold", report)
        print("标注文件及初步指标", out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", required=True, help="已有评测批次名")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if not (args.batch.isascii() and args.batch.isalnum() and
            (ROOT / args.batch / "files.csv").is_file()):
        parser.error("请指定已有的评测批次")
    os.environ["EMBEDDING_BASE_URL"] = URL
    from evaluation import rag_score as api
    if not args.execute:
        return run(api, args)
    import msvcrt
    out = ROOT / args.batch / "rag"
    out.mkdir(exist_ok=True)
    with (out / "run.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        run(api, args)


if __name__ == "__main__":
    main()
