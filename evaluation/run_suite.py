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
    try:
        running = compose("ps", "--services", "--status", "running", capture=True).stdout.split()
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        raise RuntimeError(
            f"Docker Compose 查询服务状态失败：{detail}\n"
            "请用 docker info 检查引擎连接。若 Docker Desktop 未启动，执行 docker desktop start 后续跑本批次。"
        ) from None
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


def parse_selection(values):
    selected = {}
    for value in values:
        parts = value.lower().split(":")
        if len(parts) != 3:
            raise ValueError("请使用 案例:方法:轮次，例如 c03:single:2")
        case, method, trial = parts
        repeats = REAL.get(case, (1 if case in VARIANTS else 0, 0))[0]
        if method not in evaluate.METHODS or trial not in map(str, range(1, repeats + 1)):
            raise ValueError(f"案例、方法或轮次无效 {value}")
        selected.setdefault(case, set()).add(f"{int(trial):02d}-{method}")
    return {case: sorted(keys) for case, keys in selected.items()}


def inspect_rows(folder, repeats, offset, replay, selected=None, *, historical=False):
    if folder is None:
        return [], 0
    base = folder / "comparison"
    if not (base / "plan.json").exists():
        check(not list(base.glob("*.json")), f"缺少计划 {folder}")
        return [], 0
    plan = read(base / "plan.json")
    expected = {m: evaluate.limits(m) for m in evaluate.METHODS}
    # 历史基线允许读取独立重试组，续跑仍须严格匹配本批配置。
    if historical:
        for method in ("single", "multi"):
            if "report_repairs" not in plan["limits"][method]:
                expected[method].pop("report_repairs", None)
            expected[method].pop("model_retries", None)
            if plan["limits"][method].get("model_retries") == 1:
                expected[method]["model_retries"] = 1
    # 旧版统一 5/2 和仅 Single 7/3 的计划都只能作为只读基线。
    legacy = {m: dict(cap, tool_attempts=5, model_rounds=0 if m == "rule" else 2)
              for m, cap in expected.items()}
    single_only = {**legacy, "single": expected["single"]}
    check(plan["model"] == dict(name=MODEL_NAME, provider=MODEL_PROVIDER,
                                timeout_seconds=MODEL_TIMEOUT_SECONDS, max_retries=MODEL_MAX_RETRIES)
          and (plan["limits"] == expected or (historical and plan["limits"] in (legacy, single_only)))
          and plan["methods"] == list(evaluate.METHODS) and plan["offset"] == offset
          and plan["repeats"] == repeats and ("replay" in plan) == replay
          and plan.get("selected") == selected,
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
            if selected is not None and path.stem not in selected:
                check(not path.exists(), f"发现计划外记录 {path}")
                continue
            if path.exists():
                row = read(path)
                check(row["workflow"] == method and row["trial"] == i
                      and row["limits"] == plan["limits"][method]
                      and row["incident_sha256"] == plan["incident_sha256"]
                      and row["status"] in {"completed", "failed", "timed_out"},
                      f"未完成或不匹配，请核查原记录 {path}")
                rows.append(row)
    return rows, sum(r["workflow"] != "rule" for r in rows)


def summary(row):
    return {key: row.get(key) for key in (
        "investigation_id", "status", "stop_reason", "conclusion", "seconds",
        "limits", "tool_attempts", "model_rounds", "model_calls", "model_retries", "retry_seconds",
        "report_repairs", "repair_status", "retry_succeeded", "input_tokens", "output_tokens", "incident_sha256")}


def suite(run, execute, selection=None, baseline=None):
    check(not (run / "pending.json").exists(), f"上次准备中断，请核查 {run / 'pending.json'} 和 Payment 状态")
    scope = run / "selection.json"
    if scope.exists():
        saved_scope = read(scope)
        check(not selection or selection == saved_scope["selection"], "续跑不能更改选测范围")
        check(not baseline or baseline == saved_scope["baseline"], "续跑不能更改基线")
        selection, baseline = saved_scope["selection"], saved_scope["baseline"]
        check(selection, "选测范围为空")
    elif selection:
        check(not (run / "files.csv").exists(), "已有完整批次不能改为选测，请省略 --batch")
    check(not baseline or selection, "--baseline 需要 --select")
    check(not baseline or baseline.lower() != run.name.lower(), "基线与新批次不能相同")
    freeze(run, execute)
    if execute and selection and not scope.exists():
        write_atomic(scope, json_bytes(dict(selection=selection, baseline=baseline)))
    saved = windows(run)
    cases = prepare.load_cases()
    jobs = [(c, saved.get(c), n, off, False) for c, (n, off) in REAL.items()]
    jobs += [(v, robustness.OUTPUT / run.name / v, 1, 0, True) for v in VARIANTS]
    if selection:
        jobs = [job for job in jobs if job[0] in selection]
    original = read(ROOT / baseline / "suite.json") if baseline else {}
    comparisons = {}
    remaining = calls = 0
    for code, folder, n, off, replay in jobs:
        keys = selection[code] if selection else None
        rows, _ = inspect_rows(folder, n, off, replay, keys)
        total = len(keys) if keys else n * 3
        remaining += total - len(rows)
        for method in evaluate.METHODS:
            planned = sum(k.endswith("-" + method) for k in keys) if keys else n
            pending = planned - sum(r["workflow"] == method for r in rows)
            cap = evaluate.limits(method)
            calls += pending * (cap["model_rounds"] + cap["report_calls"] + cap.get("report_repairs", 0) + cap.get("model_retries", 0))
        print(code, *(keys or []), f"已有 {len(rows)}/{total}", "回放" if replay else ("复用窗口" if folder else "新窗口"))
        if baseline:
            check(code in original, f"基线没有 {code}")
            source = Path(original[code]["folder"])
            check(source.name == code, f"基线案例不符 {source}")
            plan = read(source / "comparison" / "plan.json")
            old, _ = inspect_rows(source, n, off, replay, plan.get("selected"), historical=True)
            index = {f"{r['trial']:02d}-{r['workflow']}": r for r in old}
            for key in keys:
                check(key in index, f"基线缺少 {code}/{key}")
                previous = index[key]["limits"]
                current = evaluate.limits(index[key]["workflow"])
                if previous != current:
                    print("预算变化（工具/采证）", f"{previous['tool_attempts']}/{previous['model_rounds']}",
                          "→", f"{current['tool_attempts']}/{current['model_rounds']}")
                    print("报告修正额度", previous.get("report_repairs", 0), "→", current.get("report_repairs", 0))
                    print("额外模型重试", previous.get("model_retries", 0), "→", current.get("model_retries", 0))
                comparisons[f"{code}/{key}"] = {"before": summary(index[key])}
                print("基线", baseline, code, key, index[key].get("conclusion"), index[key].get("seconds"))
    print(f"批次 {run.name}，剩余 {remaining} 次调查，最多 {calls} 次模型调用（含报告修正和应用层重试）", flush=True)
    if not execute:
        return
    if calls:
        check(MODEL_MAX_RETRIES == 0, "本轮要求模型重试为 0")
        build_model()
    # SDK 的异步 HTTP 连接可能跨案例延迟释放。整个批次共享同一事件循环。
    with asyncio.Runner() as runner:
        run_jobs(run, cases, jobs, runner, selection, comparisons)


def run_jobs(run, cases, jobs, runner, selection, comparisons):
    lab = False
    results = {}
    for code, folder, n, off, replay in jobs:
        keys = selection[code] if selection else None
        total = len(keys) if keys else n * 3
        rows, _ = inspect_rows(folder, n, off, replay, keys)
        fresh = len(rows) < total
        if fresh:
            print(f"开始 {code}", flush=True)
            if replay:
                runner.run(robustness.run(code, run.name, start=True, offset=off, selected=keys))
            else:
                if not lab:
                    start_lab(runner)
                    lab = True
                if folder is None:
                    folder = new_window(run, code, cases[code].split == "holdout", runner)
                runner.run(evaluate.batch(folder, evaluate.read_window(folder), repeats=n,
                                          offset=off, rule_only=False, start=True, selected=keys))
            rows, _ = inspect_rows(folder, n, off, replay, keys)
        check(len(rows) == total, f"{code} 记录不完整")
        if comparisons:
            for row in rows:
                key = f"{code}/{row['trial']:02d}-{row['workflow']}"
                comparisons[key]["after"] = summary(row)
                print(key, "复测", row.get("conclusion"), row.get("seconds"), row.get("investigation_id"))
                if row["limits"].get("model_retries"):
                    print(key, "补发次数", row["model_retries"], "额外耗时（秒）", row["retry_seconds"],
                          "补发获得响应", row["retry_succeeded"] if row["model_retries"] else "未触发")
            write_atomic(run / "comparison.json", json_bytes(comparisons))
        failures = [f"{r['trial']}-{r['workflow']} {r.get('stop_reason')}"
                    for r in rows if r["status"] != "completed"]
        results[code] = dict(folder=str(folder), records=len(rows), failures=failures)
        write_atomic(run / "suite.json", json_bytes(results))
        print(f"[{len(results)}/{len(jobs)}]", code, f"已归档 {len(rows)} 条",
              *failures, folder / "comparison", flush=True)
        check(not any(r.get("stop_reason") in {"budget_violation", "measurement_error"} for r in rows),
              f"{code} 计量异常")
        agents = [r for r in rows if r["workflow"] != "rule"]
        check(selection or not fresh or code == "f04" or not all(r["status"] != "completed" for r in agents),
              f"{code} 两种模型方法全部失败，暂停排查")
    print("采集结束，失败记录仍需复核。", run / "suite.json")


def main():
    os.environ["PYTHONUTF8"] = "1"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", help="复用手册或脚本创建的批次名，省略时生成新批次")
    parser.add_argument("--select", action="append", default=[], metavar="CASE:METHOD:TRIAL",
                        help="只运行指定调查，可重复，例如 --select c03:single:2 --select c07:single:1")
    parser.add_argument("--baseline", help="只读对照批次，按选定调查生成 comparison.json")
    parser.add_argument("--execute", action="store_true", help="真实注入实验故障并调用模型")
    args = parser.parse_args()
    try:
        selection = parse_selection(args.select)
    except ValueError as exc:
        parser.error(str(exc))
    if args.baseline and not (args.baseline.isascii() and args.baseline.isalnum()
                              and (ROOT / args.baseline / "suite.json").is_file()):
        parser.error("基线批次名无效或缺少 suite.json")
    name = args.batch or datetime.now().strftime("w8%Y%m%d%H%M%S")
    if not name.isascii() or not name.isalnum() or name.startswith("week") or name in {"replay", "knowledge"}:
        parser.error("请使用独立的英数字批次名")
    run = ROOT / name
    if args.batch and not (run / "files.csv").exists():
        parser.error("找不到指定批次的 files.csv，检查拼写。新实验请省略 --batch")
    print("批次目录", run, flush=True)
    if not args.execute:
        suite(run, False, selection, args.baseline)
        return
    import msvcrt
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / "suite.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        run.mkdir(exist_ok=bool(args.batch))
        suite(run, True, selection, args.baseline)


if __name__ == "__main__":
    main()
