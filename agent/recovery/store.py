"""恢复任务的业务数据持久化。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from agent.recovery.actions import ActionPlan
from agent.schemas import now_utc


class RecoveryStore:
    """管理恢复任务的动作方案与策略结果。"""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        with closing(self.connect()) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS action_plans (
                    remediation_id TEXT PRIMARY KEY NOT NULL,
                    incident_id TEXT NOT NULL,
                    investigation_id TEXT NOT NULL,

                    status TEXT NOT NULL
                        CHECK (status IN ('prepared', 'rejected')),

                    action_id TEXT UNIQUE,
                    plan_digest TEXT,
                    plan_json TEXT,
                    rejection_reason TEXT,

                    created_at TEXT NOT NULL,

                    CHECK (
                        (
                            status = 'prepared'
                            AND action_id IS NOT NULL
                            AND plan_digest IS NOT NULL
                            AND plan_json IS NOT NULL
                            AND rejection_reason IS NULL
                        )
                        OR
                        (
                            status = 'rejected'
                            AND action_id IS NULL
                            AND plan_digest IS NULL
                            AND plan_json IS NULL
                            AND rejection_reason IS NOT NULL
                        )
                    )
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS verifications (
                    verification_id TEXT PRIMARY KEY NOT NULL,

                    remediation_id TEXT NOT NULL UNIQUE,
                    action_id TEXT NOT NULL,
                    plan_digest TEXT NOT NULL,

                    verification_environment TEXT NOT NULL,

                    passed INTEGER NOT NULL
                        CHECK (passed IN (0, 1)),

                    reason TEXT,

                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL,

                    record_json TEXT NOT NULL,

                    FOREIGN KEY (remediation_id)
                        REFERENCES action_plans(remediation_id)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS remediations (
                    remediation_id TEXT PRIMARY KEY NOT NULL,
                    incident_id TEXT NOT NULL,
                    request_key TEXT NOT NULL UNIQUE,

                    status TEXT NOT NULL,
                    stop_reason TEXT,

                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS approvals (
                    approval_id TEXT PRIMARY KEY NOT NULL,

                    remediation_id TEXT NOT NULL UNIQUE,
                    action_id TEXT NOT NULL,
                    verification_id TEXT NOT NULL,
                    plan_digest TEXT NOT NULL,

                    decision TEXT NOT NULL
                        CHECK (decision IN ('approve', 'reject')),

                    approved_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,

                    FOREIGN KEY (remediation_id)
                        REFERENCES remediations(remediation_id),

                    FOREIGN KEY (action_id)
                        REFERENCES action_plans(action_id),

                    FOREIGN KEY (verification_id)
                        REFERENCES verifications(verification_id)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS executions (
                    action_id TEXT PRIMARY KEY NOT NULL,

                    remediation_id TEXT NOT NULL UNIQUE,
                    approval_id TEXT NOT NULL UNIQUE,
                    verification_id TEXT NOT NULL,

                    plan_digest TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT,

                    before_json TEXT,
                    response_json TEXT,
                    after_json TEXT,
                    post_check_json TEXT,

                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,

                    FOREIGN KEY (action_id)
                        REFERENCES action_plans(action_id),

                    FOREIGN KEY (approval_id)
                        REFERENCES approvals(approval_id),

                    FOREIGN KEY (verification_id)
                        REFERENCES verifications(verification_id)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS execution_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,

                    action_id TEXT NOT NULL,
                    event TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,

                    FOREIGN KEY (action_id)
                        REFERENCES executions(action_id)
                )
            """)
            conn.commit()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.row_factory = sqlite3.Row
        return conn

    def save_plan(
        self,
        incident_id: str,
        plan: ActionPlan,
    ) -> None:
        with closing(self.connect()) as conn:
            conn.execute(
                """
                INSERT INTO action_plans (
                    remediation_id,
                    incident_id,
                    investigation_id,
                    status,
                    action_id,
                    plan_digest,
                    plan_json,
                    created_at
                )
                VALUES (?, ?, ?, 'prepared', ?, ?, ?, ?)
                """,
                (
                    plan.remediation_id,
                    incident_id,
                    plan.investigation_id,
                    plan.action_id,
                    plan.plan_digest,
                    plan.model_dump_json(),
                    now_utc().isoformat(),
                ),
            )
            conn.commit()

    def save_rejection(
        self,
        *,
        remediation_id: str,
        incident_id: str,
        investigation_id: str,
        reason: str,
    ) -> None:
        with closing(self.connect()) as conn:
            conn.execute(
                """
                INSERT INTO action_plans (
                    remediation_id,
                    incident_id,
                    investigation_id,
                    status,
                    rejection_reason,
                    created_at
                )
                VALUES (?, ?, ?, 'rejected', ?, ?)
                """,
                (
                    remediation_id,
                    incident_id,
                    investigation_id,
                    reason,
                    now_utc().isoformat(),
                ),
            )
            conn.commit()

    def get(self, remediation_id: str) -> dict | None:
        with closing(self.connect()) as conn:
            row = conn.execute(
                """
                SELECT *
                FROM action_plans
                WHERE remediation_id = ?
                """,
                (remediation_id,),
            ).fetchone()

        return dict(row) if row is not None else None

    def get_plan(self, remediation_id: str) -> ActionPlan | None:
        row = self.get(remediation_id)

        if row is None or row["status"] != "prepared":
            return None

        return ActionPlan.model_validate_json(row["plan_json"])
    

    def save_verification(self, record: dict) -> None:
        with closing(self.connect()) as conn:
            conn.execute(
                """
                INSERT INTO verifications (
                    verification_id,
                    remediation_id,
                    action_id,
                    plan_digest,
                    verification_environment,
                    passed,
                    reason,
                    started_at,
                    finished_at,
                    record_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["verification_id"],
                    record["remediation_id"],
                    record["action_id"],
                    record["plan_digest"],
                    record["verification_environment"],
                    int(record["passed"]),
                    record["reason"],
                    record["started_at"],
                    record["finished_at"],
                    json.dumps(record, ensure_ascii=False),
                ),
            )

            conn.commit()


    def get_verification(
        self,
        remediation_id: str,
    ) -> dict | None:
        with closing(self.connect()) as conn:
            row = conn.execute(
                """
                SELECT record_json
                FROM verifications
                WHERE remediation_id = ?
                """,
                (remediation_id,),
            ).fetchone()

        if row is None:
            return None

        return json.loads(row["record_json"])


    def create_task(
        self,
        incident_id: str,
        request_key: str,
    ) -> dict:
        remediation_id = "rem_" + uuid4().hex
        now = now_utc().isoformat()

        with closing(self.connect()) as conn:
            conn.execute(
                """
                INSERT INTO remediations (
                    remediation_id,
                    incident_id,
                    request_key,
                    status,
                    created_at,
                    updated_at
                )
                VALUES (?, ?, ?, 'queued', ?, ?)
                """,
                (
                    remediation_id,
                    incident_id,
                    request_key,
                    now,
                    now,
                ),
            )
            conn.commit()

        return self.get_task(remediation_id)

    def get_task(self, remediation_id: str) -> dict | None:
        with closing(self.connect()) as conn:
            row = conn.execute(
                """
                SELECT *
                FROM remediations
                WHERE remediation_id = ?
                """,
                (remediation_id,),
            ).fetchone()

        return dict(row) if row is not None else None

    def list_tasks_by_incident(
        self,
        incident_id: str,
    ) -> list[dict]:
        """查询指定事件的全部恢复任务，包括已经结束的任务。"""

        with closing(self.connect()) as conn:
            rows = conn.execute(
                """
                SELECT
                    remediation_id,
                    incident_id,
                    status,
                    stop_reason,
                    created_at,
                    updated_at
                FROM remediations
                WHERE incident_id = ?
                ORDER BY updated_at DESC, remediation_id DESC
                """,
                (incident_id,),
            ).fetchall()

        return [dict(row) for row in rows]

    def find_task_by_key(self, request_key: str) -> dict | None:
        with closing(self.connect()) as conn:
            row = conn.execute(
                """
                SELECT *
                FROM remediations
                WHERE request_key = ?
                """,
                (request_key,),
            ).fetchone()

        return dict(row) if row is not None else None

    def update_task(
        self,
        remediation_id: str,
        status: str,
        reason: str | None = None,
    ) -> None:
        with closing(self.connect()) as conn:
            conn.execute(
                """
                UPDATE remediations
                SET status = ?,
                    stop_reason = ?,
                    updated_at = ?
                WHERE remediation_id = ?
                """,
                (
                    status,
                    reason,
                    now_utc().isoformat(),
                    remediation_id,
                ),
            )
            conn.commit()

    def unfinished_tasks(self) -> list[dict]:
        with closing(self.connect()) as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM remediations
                WHERE status IN (
                    'queued',
                    'running',
                    'waiting_approval',
                    'resuming'
                )
                ORDER BY created_at
                """
            ).fetchall()

        return [dict(row) for row in rows]


    def get_approval(self, remediation_id: str) -> dict | None:
        with closing(self.connect()) as conn:
            row = conn.execute(
                """
                SELECT *
                FROM approvals
                WHERE remediation_id = ?
                """,
                (remediation_id,),
            ).fetchone()

        return dict(row) if row is not None else None

    def save_approval(
        self,
        *,
        remediation_id: str,
        action_id: str,
        verification_id: str,
        plan_digest: str,
        decision: str,
        approved_by: str,
    ) -> dict:
        approval_id = "apr_" + uuid4().hex
        now = now_utc().isoformat()

        with closing(self.connect()) as conn:
            conn.execute(
                """
                INSERT INTO approvals (
                    approval_id,
                    remediation_id,
                    action_id,
                    verification_id,
                    plan_digest,
                    decision,
                    approved_by,
                    created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval_id,
                    remediation_id,
                    action_id,
                    verification_id,
                    plan_digest,
                    decision,
                    approved_by,
                    now,
                ),
            )

            conn.execute(
                """
                UPDATE remediations
                SET status = 'resuming',
                    updated_at = ?
                WHERE remediation_id = ?
                """,
                (now, remediation_id),
            )

            conn.commit()

        return self.get_approval(remediation_id)


    def claim_execution(
        self,
        plan: ActionPlan,
        approval: dict,
        before: dict,
    ) -> bool:
        now = now_utc().isoformat()

        with closing(self.connect()) as conn:
            cursor = conn.execute(
                """
                INSERT INTO executions (
                    action_id,
                    remediation_id,
                    approval_id,
                    verification_id,
                    plan_digest,
                    status,
                    before_json,
                    created_at,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, 'claimed', ?, ?, ?)
                ON CONFLICT(action_id) DO NOTHING
                """,
                (
                    plan.action_id,
                    plan.remediation_id,
                    approval["approval_id"],
                    approval["verification_id"],
                    plan.plan_digest,
                    json.dumps(before),
                    now,
                    now,
                ),
            )

            claimed = cursor.rowcount == 1

            if claimed:
                conn.execute(
                    """
                    INSERT INTO execution_events (
                        action_id,
                        event,
                        detail_json,
                        created_at
                    )
                    VALUES (?, 'claimed', ?, ?)
                    """,
                    (
                        plan.action_id,
                        json.dumps(before),
                        now,
                    ),
                )

            conn.commit()

        return claimed

    def update_execution(
        self,
        action_id: str,
        *,
        expected_status: str,
        status: str,
        reason: str | None = None,
        response: dict | None = None,
        after: dict | None = None,
        post_check: dict | None = None,
    ) -> None:
        now = now_utc().isoformat()

        detail = {
            "reason": reason,
            "response": response,
            "after": after,
            "post_check": post_check,
        }

        with closing(self.connect()) as conn:
            cursor = conn.execute(
                """
                UPDATE executions
                SET status = ?,
                    reason = ?,
                    response_json = COALESCE(?, response_json),
                    after_json = COALESCE(?, after_json),
                    post_check_json = COALESCE(?, post_check_json),
                    updated_at = ?
                WHERE action_id = ?
                  AND status = ?
                """,
                (
                    status,
                    reason,
                    json.dumps(response) if response is not None else None,
                    json.dumps(after) if after is not None else None,
                    json.dumps(post_check) if post_check is not None else None,
                    now,
                    action_id,
                    expected_status,
                ),
            )

            if cursor.rowcount != 1:
                raise ValueError("执行记录状态冲突")

            conn.execute(
                """
                INSERT INTO execution_events (
                    action_id,
                    event,
                    detail_json,
                    created_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (
                    action_id,
                    status,
                    json.dumps(detail, ensure_ascii=False),
                    now,
                ),
            )

            conn.commit()

    def get_execution(
        self,
        remediation_id: str,
    ) -> dict | None:
        with closing(self.connect()) as conn:
            row = conn.execute(
                """
                SELECT *
                FROM executions
                WHERE remediation_id = ?
                """,
                (remediation_id,),
            ).fetchone()

        if row is None:
            return None

        result = dict(row)

        for name in (
            "before",
            "response",
            "after",
            "post_check",
        ):
            value = result.pop(f"{name}_json")

            result[name] = (
                json.loads(value)
                if value is not None
                else None
            )

        return result

    def execution_events(
        self,
        action_id: str,
    ) -> list[dict]:
        with closing(self.connect()) as conn:
            rows = conn.execute(
                """
                SELECT event, detail_json, created_at
                FROM execution_events
                WHERE action_id = ?
                ORDER BY id
                """,
                (action_id,),
            ).fetchall()

        return [
            {
                "event": row["event"],
                "detail": json.loads(row["detail_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]