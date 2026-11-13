"""Repeatable fault controls scoped to this repository's fixed Compose project."""

import argparse
import json
from pathlib import Path
import subprocess
import time

import httpx

ROOT = Path(__file__).resolve().parents[2]
PROJECT = "agentops-week02-lab"


def compose(*args, capture=False):
    command = ["docker", "compose", "--project-name", PROJECT, "--file", str(ROOT / "compose.yaml")]
    return subprocess.run([*command, *args],
                          cwd=ROOT, check=True, text=True, encoding="utf-8",
                          capture_output=capture, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def wait_ready(url):
    with httpx.Client(timeout=2, trust_env=False) as client:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                if client.get(url + "/ready").status_code == 200:
                    return
            except httpx.RequestError:
                pass
            time.sleep(0.2)
    raise RuntimeError(f"Service not ready: {url}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["delay", "pool", "stop-payment", "recover", "status", "logs", "reset"])
    parser.add_argument("--seconds", type=float, default=5)
    args = parser.parse_args()
    # Read the resolved token, but never print the resolved config (it contains credentials).
    config = json.loads(compose("config", "--format", "json", capture=True).stdout)
    if config.get("name") != PROJECT:
        raise RuntimeError("Unexpected Compose project")
    token = str(config["services"]["payment"]["environment"]["LAB_TOKEN"])
    headers = {"X-Lab-Token": token}
    if args.action == "stop-payment":
        compose("stop", "--timeout", "2", "payment")
        return
    if args.action == "logs":
        compose("logs", "--no-color", "--tail", "100", "order", "payment")
        return
    if args.action == "reset":
        # Stop producers first. The inner reset adds DB name/host/marker checks.
        compose("stop", "order", "payment")
        compose("run", "--rm", "--no-deps", "migrate", "python", "-m", "app.scripts.reset_lab")
        compose("up", "-d", "payment", "order")
        wait_ready("http://127.0.0.1:8001")
        return
    if args.action == "recover":
        compose("start", "payment")
        wait_ready("http://127.0.0.1:8002")
    with httpx.Client(timeout=5, trust_env=False) as client:
        if args.action in {"delay", "pool", "recover"}:
            response = client.put("http://127.0.0.1:8002/lab/faults", headers=headers,
                                  json={"delay_seconds": args.seconds if args.action == "delay" else 0,
                                        "db_hold_seconds": args.seconds if args.action == "pool" else 0})
        else:
            response = client.get("http://127.0.0.1:8002/lab/faults", headers=headers)
        response.raise_for_status()
        print(json.dumps(response.json(), ensure_ascii=False))


if __name__ == "__main__":
    main()
