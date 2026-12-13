"""将一次调查的证据和原始查询结果保存到本地。"""

import re
import json
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from agent.investigation.projection import model_evidence
from agent.schemas import Evidence, ServiceName
from app.observability.queries import window


ROOT = Path(__file__).resolve().parents[1] / "artifacts" / "investigations"


def json_bytes(value) -> bytes:
    """用固定格式把数据转成 UTF-8 字节。"""
    text = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
        allow_nan=False,
    )
    return text.encode("utf-8")


def write_atomic(path: Path, data: bytes) -> None:
    """先写完临时文件，再用它替换目标文件。"""
    temp = NamedTemporaryFile(dir=path.parent, delete=False)
    temp_path = Path(temp.name)

    try:
        with temp:
            temp.write(data)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


class EvidenceStore:
    """管理一次调查的目录、原始文件和证据索引。"""

    def __init__(
        self,
        root: Path = ROOT,
        *,
        investigation_id: str | None = None,
    ):
        if investigation_id is not None:
            if not re.fullmatch(r"inv_[0-9a-f]{32}", investigation_id):
                raise ValueError("调查编号格式不正确")

        self.investigation_id = investigation_id or "inv_" + uuid4().hex
        self.folder = root / self.investigation_id
        self.index_path = self.folder / "evidence.json"
        raw_dir = self.folder / "raw"

        if investigation_id is None:
            raw_dir.mkdir(parents=True)
            write_atomic(self.index_path, json_bytes({}))
        elif not self.index_path.is_file() or not raw_dir.is_dir():
            raise FileNotFoundError(f"调查目录尚未初始化：{self.folder}")

    def save(
        self,
        *,
        source: str,
        kind: str,
        service: ServiceName,
        start: datetime,
        end: datetime,
        query: dict,
        payload: dict,
        summary: str,
        observations: dict,
        quality: str,
    ) -> Evidence:
        """保存一份查询结果，并返回可供后续报告引用的 Evidence。"""

        # 1. 统一时间格式，计算原始文件的哈希。
        start, end = window(service, start, end)
        raw = json_bytes(payload)
        raw_hash = sha256(raw).hexdigest()

        # 2. 用查询条件和结果生成稳定的证据编号。
        key = [
            source, kind, service,
            start.isoformat(), end.isoformat(),
            query, raw_hash,
        ]
        evidence_id = "ev_" + sha256(json_bytes(key)).hexdigest()[:24]
        raw_ref = f"raw/{evidence_id}.json"

        # 3. 用你已经写好的模型校验证据，再开始写文件。
        evidence = Evidence(
            evidence_id=evidence_id,
            investigation_id=self.investigation_id,
            source=source,
            kind=kind,
            service_names=[service],
            start=start,
            end=end,
            query=query,
            raw_ref=raw_ref,
            raw_sha256=raw_hash,
            summary=summary,
            observations=observations,
            quality=quality,
        )
        projected = model_evidence(evidence)
        evidence.observations = projected["observations"]
        evidence.truncated = projected["truncated"]

        index = json.loads(self.index_path.read_text(encoding="utf-8"))
        raw_path = self.folder / raw_ref

        # 4. 先保证原始数据已经落盘。
        if raw_path.exists():
            if raw_path.read_bytes() != raw:
                raise ValueError(f"已有证据文件内容不一致：{raw_path}")
        else:
            write_atomic(raw_path, raw)

        # 5. 相同证据重复保存时，返回第一次保存的记录。
        if evidence_id in index:
            return Evidence.model_validate(index[evidence_id])

        index[evidence_id] = evidence.model_dump(mode="json")
        write_atomic(self.index_path, json_bytes(index))
        return evidence


if __name__ == "__main__":
    from datetime import timedelta

    from agent.schemas import now_utc
    from agent.tools import query_metrics

    # 固定一次查询的时间窗。
    end = now_utc()
    start = end - timedelta(minutes=5)

    # 调用上一个文件里的工具，拿到 Prometheus 的真实响应。
    payload = query_metrics("order", start, end, metric="up")

    # Prometheus 将采样点放在每条时间序列的 values 里面。
    series = payload["data"]["result"]
    sample_count = sum(len(item["values"]) for item in series)

    store = EvidenceStore()
    record = store.save(
        source="prometheus",
        kind="metrics",
        service="order",
        start=start,
        end=end,
        query={"metric": "up"},
        payload=payload,
        summary=f"在查询窗口内返回了 {sample_count} 个 Order up 指标采样点。",
        observations={"sample_count": sample_count},
        quality="observed" if sample_count > 0 else "empty",
    )

    print("调查目录：", store.folder)
    print("证据编号：", record.evidence_id)
    print("原始文件：", store.folder / record.raw_ref)
    print("证据索引：", store.index_path)
