"""一键运行真实窗口对照和固定回放。默认仅预览，不启动服务。"""
import argparse
import asyncio
import csv
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import httpx

from agent.config import PROJECT_ROOT, MODEL_MAX_RETRIES, MODEL_NAME, MODEL_PROVIDER, MODEL_TIMEOUT_SECONDS
from agent.investigation.model import build_model
from agent.recovery.execution import PrimaryLab
from agent.storage import json_bytes, write_atomic
from app.scripts.lab import compose
from evaluation import evaluate, prepare, robustness
from evaluation.replay import VARIANTS

REAL = {"c01": (3, 0), "c02": (3, 1), "c03": (3, 2), "c07": (1, 0),
        "c04": (1, 0), "c05": (1, 1), "c06": (1, 2)}
ROOT = prepare.OUTPUT
READY = ("8001/ready", "8002/ready", "9090/-/ready", "3100/ready", "3200/ready")


def read(path):
    return json.loads(path.read_bytes())


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def sources():
    paths = [p for name in ("agent", "app", "evaluation", "knowledge")
             for p in (PROJECT_ROOT / name).rglob("*") if p.suffix in {".py", ".json", ".md"}]
    return {str(p): sha256(p.read_bytes()).hexdigest() for p in sorted(paths)}


def freeze(run, execute):
    path = run / "files.csv"
    current = sources()
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as f:
            old = {row["Path"]: row["Hash"].lower() for row in csv.DictReader(f)}
        # 兼容手册创建的批次。新增调度脚本、测试和说明文档不改变被测方法。
        def relevant(p):
            file = Path(p)
            return (file not in {PROJECT_ROOT / "evaluation" / name for name in ("run_suite.py", "run_rag.py")}
                    and not file.name.startswith("test_")
                    and (file.suffix != ".md" or "knowledge" in file.parts))
        changed = [p for p in old.keys() | current.keys()
                   if relevant(p) and old.get(p) != current.get(p)]
        check(not changed, f"被测代码或数据已变化，请另开批次 {changed[:4]}")
    elif execute:
        with path.open("x", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["Algorithm", "Hash", "Path"])
            writer.writerows(("SHA256", h, p) for p, h in current.items())
        for name, args in (("head", ["rev-parse", "HEAD"]), ("status", ["status", "--short"])):
            data = subprocess.check_output(["git", *args], cwd=PROJECT_ROOT)
            (run / f"{name}.txt").write_bytes(data)


def no_recovery():
    db = PROJECT_ROOT / "artifacts/recovery/live_recovery.sqlite"
    if db.exists():
        conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
        try:
            pending = conn.execute("SELECT status FROM remediations WHERE status IN "
                                   "('queued','running','waiting_approval','resuming') LIMIT 1").fetchone()
            check(not pending, f"存在未结束的恢复任务 {pending}")
        finally:
            conn.close()


def ready(runner):
    deadline = time.monotonic() + 150
    with httpx.Client(timeout=3, trust_env=False) as client:
        while True:
            try:
                for endpoint in READY:
                    client.get("http://127.0.0.1:" + endpoint).raise_for_status()
                break
            except httpx.HTTPError:
                check(time.monotonic() < deadline, f"服务未就绪 {endpoint}")
                time.sleep(3)
    faults = runner.run(PrimaryLab.from_compose().read_faults())
    check(faults == prepare.FaultSettings(), "发现非默认故障开关，停止实验")


def start_lab(runner):
    no_recovery()
    compose("config", "--quiet")
    PrimaryLab.from_compose()
    running = compose("ps", "--services", "--status", "running", capture=True).stdout.split()
    if not running:
        compose("up", "-d", "--build")
    else:
        check({"order", "payment", "postgres", "prometheus", "loki", "tempo",
               "otel-collector", "alloy"} <= set(running), "主栈部分运行，先检查 docker compose ps -a")
    compose("ps", "-a")
    ready(runner)


def windows(run):
    path = run / "windows.txt"
    result = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if not line.strip():
                continue
            folder = Path(line.strip()).resolve()
            check(folder.parent.parent == ROOT.resolve() and folder.name in REAL, f"窗口路径异常 {folder}")
            check(result.setdefault(folder.name, folder) == folder, f"重复窗口 {folder.name}")
            evaluate.read_window(folder)
    return result


def new_window(run, case, holdout, runner):
    no_recovery()
    ready(runner)
    pending = run / "pending.json"
    with pending.open("xb") as f:
        f.write(json_bytes({"case": case}))
    cmd = [sys.executable, "-u", "-m", "evaluation.prepare", case, "--execute"]
    if holdout:
        cmd.append("--holdout")
    folder = None
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, encoding="utf-8", cwd=PROJECT_ROOT,
                          env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}) as proc:
        for line in proc.stdout:
            print(line, end="", flush=True)
            if line.startswith("实验目录 "):
                folder = Path(line.split(" ", 1)[1].strip()).resolve()
                write_atomic(pending, json_bytes({"case": case, "folder": str(folder)}))
    check(proc.returncode == 0 and folder and folder.name == case and folder.parent.parent == ROOT.resolve(),
          f"{case} 准备未成功，暂停检查 {pending}")
    evaluate.read_window(folder)
    ready(runner)
    with (run / "windows.txt").open("a", encoding="utf-8") as f:
        print(folder, file=f)
    pending.unlink()
    return folder


def inspect_rows(folder, repeats, offset, replay):
    if folder is None:
        return [], 0
    base = folder / "comparison"
    if not (base / "plan.json").exists():
        check(not list(base.glob("*.json")), f"缺少计划 {folder}")
        return [], 0
    plan = read(base / "plan.json")
    check(plan["model"] == dict(name=MODEL_NAME, provider=MODEL_PROVIDER,
                                timeout_seconds=MODEL_TIMEOUT_SECONDS, max_retries=MODEL_MAX_RETRIES)
          and plan["limits"] == {m: evaluate.limits(m) for m in evaluate.METHODS}
          and plan["methods"] == list(evaluate.METHODS) and plan["offset"] == offset
          and plan["repeats"] == repeats and ("replay" in plan) == replay,
          f"模型、顺序或预算发生变化 {folder}")
    if replay:
        snap = read(folder / "snapshot.json")
        incident = snap["incident"]
        check(plan["replay"]["variant"] == folder.name and
              sha256(json_bytes(snap["data"])).hexdigest() == plan["replay"]["data_sha256"],
              f"回放快照不匹配 {folder}")
    else:
        incident = read(folder / "incident.json")
    check(plan["incident_sha256"] == sha256(json_bytes(incident)).hexdigest(), f"事件不匹配 {folder}")
    rows = []
    for i in range(1, repeats + 1):
        for method in evaluate.METHODS:
            path = base / f"{i:02d}-{method}.json"
            if path.exists():
                row = read(path)
                check(row["workflow"] == method and row["trial"] == i
                      and row["incident_sha256"] == plan["incident_sha256"]
                      and row["status"] in {"completed", "failed", "timed_out"},
                      f"未完成或不匹配，请核查原记录 {path}")
                rows.append(row)
    return rows, sum(r["workflow"] != "rule" for r in rows)


def suite(run, execute):
    check(not (run / "pending.json").exists(), f"上次准备中断，请核查 {run / 'pending.json'} 和 Payment 状态")
    freeze(run, execute)
    saved = windows(run)
    cases = prepare.load_cases()
    jobs = [(c, saved.get(c), n, off, False) for c, (n, off) in REAL.items()]
    jobs += [(v, robustness.OUTPUT / run.name / v, 1, 0, True) for v in VARIANTS]
    remaining = calls = 0
    for code, folder, n, off, replay in jobs:
        rows, agents = inspect_rows(folder, n, off, replay)
        remaining += n * 3 - len(rows)
        calls += (n * 2 - agents) * 3
        print(code, f"已有 {len(rows)}/{3*n}", "回放" if replay else ("复用窗口" if folder else "新窗口"))
    print(f"批次 {run.name}，剩余 {remaining} 次调查，最多 {calls} 次模型调用（不含重试）", flush=True)
    if not execute:
        return
    if calls:
        check(MODEL_MAX_RETRIES == 0, "本轮要求模型重试为 0")
        build_model()
    # SDK 的异步 HTTP 连接可能跨案例延迟释放。整个批次共享同一事件循环。
    with asyncio.Runner() as runner:
        run_jobs(run, cases, jobs, runner)


def run_jobs(run, cases, jobs, runner):
    lab = False
    results = {}
    for code, folder, n, off, replay in jobs:
        rows, _ = inspect_rows(folder, n, off, replay)
        fresh = len(rows) < n * 3
        if fresh:
            print(f"开始 {code}", flush=True)
            if replay:
                runner.run(robustness.run(code, run.name, start=True, offset=off))
            else:
                if not lab:
                    start_lab(runner)
                    lab = True
                if folder is None:
                    folder = new_window(run, code, cases[code].split == "holdout", runner)
                runner.run(evaluate.batch(folder, evaluate.read_window(folder), repeats=n,
                                          offset=off, rule_only=False, start=True))
            rows, _ = inspect_rows(folder, n, off, replay)
        check(len(rows) == 3*n, f"{code} 记录不完整")
        failures = [f"{r['trial']}-{r['workflow']} {r.get('stop_reason')}"
                    for r in rows if r["status"] != "completed"]
        results[code] = dict(folder=str(folder), records=len(rows), failures=failures)
        write_atomic(run / "suite.json", json_bytes(results))
        print(f"[{len(results)}/{len(jobs)}]", code, f"已归档 {len(rows)} 条",
              *failures, folder / "comparison", flush=True)
        check(not any(r.get("stop_reason") in {"budget_violation", "measurement_error"} for r in rows),
              f"{code} 计量异常")
        agents = [r for r in rows if r["workflow"] != "rule"]
        check(not fresh or code == "f04" or not all(r["status"] != "completed" for r in agents),
              f"{code} 两种模型方法全部失败，暂停排查")
    print("采集结束，失败记录仍需复核。", run / "suite.json")


def main():
    os.environ["PYTHONUTF8"] = "1"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", help="复用手册或脚本创建的批次名，省略时生成新批次")
    parser.add_argument("--execute", action="store_true", help="真实注入实验故障并调用模型")
    args = parser.parse_args()
    name = args.batch or datetime.now().strftime("w8%Y%m%d%H%M%S")
    if not name.isascii() or not name.isalnum() or name.startswith("week") or name in {"replay", "knowledge"}:
        parser.error("请使用独立的英数字批次名")
    run = ROOT / name
    if args.batch and not (run / "files.csv").exists():
        parser.error("找不到指定批次的 files.csv，检查拼写。新实验请省略 --batch")
    print("批次目录", run, flush=True)
    if not args.execute:
        suite(run, False)
        return
    import msvcrt
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / "suite.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        run.mkdir(exist_ok=bool(args.batch))
        suite(run, True)


if __name__ == "__main__":
    main()
