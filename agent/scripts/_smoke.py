"""联调命令共享的时间窗参数和证据校验。"""

import argparse
import json
from datetime import timedelta
from hashlib import sha256

from pydantic import ValidationError

from agent.schemas import Evidence, IncidentCreate, now_utc
from agent.storage import EvidenceStore


def add_window_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--service", choices=("order", "payment"), default="order")
    parser.add_argument("--start", help="含时区的 ISO 8601 开始时间")
    parser.add_argument("--end", help="含时区的 ISO 8601 结束时间")


def parse_incident(
    parser: argparse.ArgumentParser, args: argparse.Namespace, symptom: str,
) -> IncidentCreate:
    if (args.start is None) != (args.end is None):
        parser.error("--start 和 --end 需要一起提供")
    end = now_utc()
    try:
        return IncidentCreate(
            service_name=args.service,
            start=args.start if args.start is not None else end - timedelta(minutes=5),
            end=args.end if args.end is not None else end,
            symptom=symptom,
        )
    except ValidationError as exc:
        parser.error(str(exc))


def check_archive(store: EvidenceStore, records: list[Evidence]) -> None:
    index = json.loads(store.index_path.read_bytes())
    expected_ids = {record.evidence_id for record in records}
    if set(index) != expected_ids:
        raise ValueError("归档索引的证据编号与本次查询结果不一致")

    for record in records:
        if record.investigation_id != store.investigation_id:
            raise ValueError(f"证据归属错误：{record.evidence_id}")
        if index[record.evidence_id] != record.model_dump(mode="json"):
            raise ValueError(f"归档内容不一致：{record.evidence_id}")
        if record.raw_ref != f"raw/{record.evidence_id}.json":
            raise ValueError(f"原始文件引用错误：{record.evidence_id}")
        raw = (store.folder / record.raw_ref).read_bytes()
        if sha256(raw).hexdigest() != record.raw_sha256:
            raise ValueError(f"原始文件哈希不一致：{record.evidence_id}")
        print(record.kind, record.quality, record.evidence_id)

    print("证据索引", store.index_path)
