"""固定合成证据实验入口，默认仅打印计划。"""

import argparse
import asyncio
import json
from hashlib import sha256
from pathlib import Path

from agent.config import PROJECT_ROOT
from agent.mcp_client import use_backend
from agent.storage import json_bytes
from evaluation.evaluate import batch
from evaluation.replay import ALIASES, VARIANTS, backend_factory, snapshot


OUTPUT = PROJECT_ROOT / "artifacts" / "evaluation" / "replay"


async def run(code, batch_id, *, start=False, offset=0, selected=None):
    code = ALIASES.get(code, code)
    incident, data = snapshot(code)
    folder = OUTPUT / batch_id / code
    payload = {"incident": incident.model_dump(mode="json"), "data": data}
    meta = {
        "source": "synthetic", "variant": code,
        "aliases": [k for k, v in ALIASES.items() if v == code],
        "data_sha256": sha256(json_bytes(data)).hexdigest(),
        "adapter_sha256": sha256(Path(__file__).with_name("replay.py").read_bytes()).hexdigest(),
    }
    if start:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "snapshot.json"
        if path.exists():
            if json.loads(path.read_bytes()) != payload:
                raise ValueError("回放数据不同，请另建批次")
        else:
            with path.open("xb") as file:
                file.write(json_bytes(payload))

    # 实验编号、开关与快照均只供调度和模拟后端使用。
    with use_backend(backend_factory(data)):
        return await batch(folder, incident, repeats=1, offset=offset, rule_only=False,
                           start=start, replay=meta, selected=selected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("variant", choices=(*VARIANTS, *ALIASES))
    parser.add_argument("batch_id")
    parser.add_argument("--offset", type=int, default=0, choices=(0, 1, 2))
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if not args.batch_id.isascii() or not args.batch_id.isalnum():
        parser.error("批次名仅允许英文字母和数字")
    return asyncio.run(run(args.variant, args.batch_id, start=args.execute, offset=args.offset))


if __name__ == "__main__":
    raise SystemExit(main())