import unittest
from datetime import timedelta, timezone

from pydantic import ValidationError

from agent.schemas import Evidence, Incident, IncidentCreate
from agent.tests.fixtures import END, START, incident


class IncidentTests(unittest.TestCase):
    def test_offset_is_normalized_to_utc(self):
        utc_plus_eight = timezone(timedelta(hours=8))
        data = incident().model_dump()
        data["start"] = START.astimezone(utc_plus_eight).isoformat()
        data["end"] = END.astimezone(utc_plus_eight).isoformat()

        normalized = IncidentCreate.model_validate(data)
        self.assertEqual((normalized.start.isoformat(), normalized.end.isoformat()),
                         (START.isoformat(), END.isoformat()))
        self.assertRegex(Incident(**normalized.model_dump()).incident_id, r"^inc_[0-9a-f]{32}$")

    def test_rejects_invalid_input(self):
        for changes in (
            {"start": START.replace(tzinfo=None)},
            {"start": END},
            {"start": END + timedelta(seconds=1)},
            {"start": END - timedelta(hours=1, seconds=1)},
            {"service_name": "other"},
            {"symptom": ""},
            {"extra": True},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                IncidentCreate.model_validate({**incident().model_dump(), **changes})

    def test_evidence_rejects_invalid_hash(self):
        with self.assertRaises(ValidationError) as ctx:
            Evidence(
                evidence_id="ev_" + "a" * 24,
                investigation_id="inv_" + "a" * 32,
                source="prometheus",
                kind="metrics",
                service_names=["order"],
                start=START,
                end=END,
                query={},
                raw_ref="raw/example.json",
                raw_sha256="invalid",
                summary="测试证据",
                observations={},
                quality="observed",
            )
        self.assertEqual([error["loc"] for error in ctx.exception.errors()], [("raw_sha256",)])
