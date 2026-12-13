"""用临时数据库检查真实 Payment 恢复路由和条件更新。"""

import os
from unittest.mock import patch

from app.db.repositories import PaymentRepository
from app.models import FaultSettings
from app.payment import create_app
from app.tests.support import DatabaseTestCase


class PaymentRecoveryTests(DatabaseTestCase):
    async def test_only_expected_delay_can_be_cleared(self):
        repo = PaymentRepository(self.db)
        app = create_app(database_url=self.url, lab_mode=True, lab_token="fixture")
        path = "/lab/faults/restore-delay"
        body = {"expected_delay_seconds": 5}
        async with self.client(app) as client:
            self.assertEqual((await client.put(path, json=body)).status_code, 403)
            client.headers["X-Lab-Token"] = "fixture"
            with patch.dict(os.environ, LAB_ENVIRONMENT="sandbox"):
                self.assertEqual((await client.put(path, json=body)).status_code, 403)
            with patch.dict(os.environ, LAB_ENVIRONMENT="lab-primary"):
                response = await client.get("/lab/faults")
                self.assertEqual(response.headers["X-Lab-Environment"], "lab-primary")
                for settings in (FaultSettings(delay_seconds=4),
                                 FaultSettings(delay_seconds=5, decline_payments=True),
                                 FaultSettings(delay_seconds=5, db_hold_seconds=1)):
                    await repo.set_faults(settings)
                    self.assertEqual((await client.put(path, json=body)).status_code, 409)
                    self.assertEqual(await repo.faults(), settings)
                await repo.set_faults(FaultSettings(delay_seconds=5))
                bad = await client.put(path, json={**body, "decline_payments": False})
                self.assertEqual(bad.status_code, 422)
                self.assertEqual((await client.put(path, json=body)).status_code, 200)
                self.assertEqual(await repo.faults(), FaultSettings())
                self.assertEqual((await client.put(path, json=body)).status_code, 409)
