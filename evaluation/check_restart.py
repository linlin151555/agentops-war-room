"""Smoke-test two real API starts on a temporary copy of one finished job."""

import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def server(command, cwd, url):
    process = subprocess.Popen(command, cwd=cwd, env={**os.environ, "WAR_ROOM_MODE": "disabled"})
    try:
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError(f"Server exited before readiness: {url}")
            try:
                with urlopen(url, timeout=1):
                    break
            except URLError:
                time.sleep(0.2)
        else:
            raise TimeoutError(url)
        yield
    finally:
        process.terminate()
        process.wait(timeout=10)


def check(tmp):
    source = ROOT / "artifacts"
    for path in sorted(source.glob("investigations/inv_*/investigation.json")):
        job = json.loads(path.read_bytes())
        if job["status"] == "completed" and job["report_available"]:
            break
    else:
        raise RuntimeError("Need a completed API investigation with a report")

    # The default archive root is relative to agent/storage.py.
    for package in ("agent", "app"):
        for file in (ROOT / package).rglob("*.py"):
            dest = tmp / file.relative_to(ROOT)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, dest)
    incident = source / "incidents" / f"{job['incident_id']}.json"
    target = tmp / "artifacts" / "incidents"
    target.mkdir(parents=True)
    shutil.copyfile(incident, target / incident.name)
    folder = tmp / "artifacts" / "investigations" / path.parent.name
    folder.mkdir(parents=True)
    for name in ("investigation.json", "report.json", "events.jsonl", "evidence.json"):
        shutil.copyfile(path.parent / name, folder / name)

    vite = ["node", "node_modules/vite/bin/vite.js"]
    api = [sys.executable, "-m", "uvicorn", "agent.api:app", "--port", "8010", "--workers", "1"]
    with server(vite, ROOT / "console", "http://127.0.0.1:5173"):
        for _ in range(2):
            with server(api, tmp, "http://127.0.0.1:8010/health"):
                subprocess.run(["node", "check_history.cjs", str(folder)], cwd=Path(__file__).parent, check=True)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        check(Path(directory))
