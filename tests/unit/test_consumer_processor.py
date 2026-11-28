"""The Lambda consumer: decoding, quarantine, idempotency and partial batch failures."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from clintrial.consumer.processor import BatchProcessor, InvalidRecordError, decode_record
from clintrial.consumer.quarantine import S3Quarantine
from clintrial.domain.events import AdverseEvent, AdverseEventSeverity, TrialEvent
from clintrial.domain.identifiers import PatientId, SiteId, StudyId
from clintrial.domain.synthetic import TrialEventGenerator
from clintrial.persistence.repository import SaveOutcome, TrialStateRepository
from tests.unit.conftest import FakeAws

pytestmark = pytest.mark.unit

T0 = datetime(2026, 5, 9, 12, 0, 0, tzinfo=UTC)


def kinesis_record(data: bytes, sequence: str, partition_key: str = "P-1") -> dict[str, Any]:
    """Shape of one record in a Lambda Kinesis event."""
    return {
        "eventSource": "aws:kinesis",
        "eventSourceARN": "arn:aws:kinesis:eu-west-2:000000000000:stream/test",
        "kinesis": {
            "data": base64.b64encode(data).decode("ascii"),
            "sequenceNumber": sequence,
            "partitionKey": partition_key,
            "approximateArrivalTimestamp": 1778328000.0,
        },
    }


def event_record(event: TrialEvent, sequence: str) -> dict[str, Any]:
    # Exactly what the producer sends: model_dump_json() bytes.
    return kinesis_record(event.model_dump_json().encode(), sequence, str(event.patient_id))


def _adverse_event() -> AdverseEvent:
    return AdverseEvent(
        study_id=StudyId("NCT04567890"),
        site_id=SiteId("SITE-LON-001"),
        patient_id=PatientId("P-10001"),
        event_timestamp=T0,
        preferred_term="Rash",
        severity=AdverseEventSeverity.GRADE_2_MODERATE,
        onset_date=T0 - timedelta(days=2),
    )


@pytest.fixture
def wired(fake_aws: FakeAws) -> tuple[BatchProcessor, TrialStateRepository, FakeAws]:
    repo = TrialStateRepository(client=fake_aws.dynamodb, table_name=fake_aws.table)
    quarantine = S3Quarantine(client=fake_aws.s3, bucket=fake_aws.bucket)
    return BatchProcessor(store=repo, quarantine=quarantine), repo, fake_aws


def _quarantined(aws: FakeAws) -> list[dict[str, Any]]:
    listing = aws.s3.list_objects_v2(Bucket=aws.bucket, Prefix="quarantine/")
    bodies = []
    for obj in listing.get("Contents", []):
        body = aws.s3.get_object(Bucket=aws.bucket, Key=obj["Key"])["Body"].read()
        bodies.append(json.loads(body))
    return bodies


class TestDecode:
    def test_round_trips_producer_payload(self) -> None:
        event = _adverse_event()
        assert decode_record(event_record(event, "1")) == event

    @pytest.mark.parametrize(
        ("data", "reason"),
        [
            (b"\xff\xfe not utf-8", "not valid UTF-8 JSON"),
            (b"{not json", "not valid UTF-8 JSON"),
            (b'{"event_type": "adverse_event"}', "failed domain validation"),
            (b'{"event_type": "teleport"}', "failed domain validation"),
        ],
    )
    def test_invalid_payloads_name_the_reason(self, data: bytes, reason: str) -> None:
        with pytest.raises(InvalidRecordError, match=reason):
            decode_record(kinesis_record(data, "1"))

    def test_bad_base64(self) -> None:
        record = kinesis_record(b"x", "1")
        record["kinesis"]["data"] = "!!!not-base64!!!"
        with pytest.raises(InvalidRecordError, match="base64"):
            decode_record(record)


class TestBatch:
    def test_stores_a_realistic_batch(
        self, wired: tuple[BatchProcessor, TrialStateRepository, FakeAws]
    ) -> None:
        processor, repo, _ = wired
        events = TrialEventGenerator(seed=7, n_patients=5).stream(40)
        records = [event_record(e, str(i)) for i, e in enumerate(events)]

        summary = processor.process(records)

        assert summary.received == 40
        assert summary.stored == 40
        assert summary.response() == {"batchItemFailures": []}
        total = 0
        for patient in {str(e.patient_id) for e in events}:
            profile = repo.get_patient_profile(patient)
            assert profile is not None
            total += profile["event_count"]
        assert total == 40

    def test_replaying_a_batch_changes_nothing(
        self, wired: tuple[BatchProcessor, TrialStateRepository, FakeAws]
    ) -> None:
        processor, repo, _ = wired
        events = TrialEventGenerator(seed=11, n_patients=3).stream(15)
        records = [event_record(e, str(i)) for i, e in enumerate(events)]

        processor.process(records)
        replay = processor.process(records)

        assert replay.stored == 0
        assert replay.duplicates == 15
        total = sum(
            (repo.get_patient_profile(p) or {}).get("event_count", 0)
            for p in {str(e.patient_id) for e in events}
        )
        assert total == 15

    def test_invalid_record_is_quarantined_and_batch_continues(
        self, wired: tuple[BatchProcessor, TrialStateRepository, FakeAws]
    ) -> None:
        processor, repo, aws = wired
        good = _adverse_event()
        records = [
            kinesis_record(b'{"event_type": "adverse_event"}', "100"),
            event_record(good, "101"),
        ]

        summary = processor.process(records)

        assert summary.quarantined == 1
        assert summary.stored == 1
        assert summary.response() == {"batchItemFailures": []}
        assert repo.get_event(str(good.event_id)) == good
        [entry] = _quarantined(aws)
        assert entry["sequence_number"] == "100"
        assert entry["reason"].startswith("failed domain validation")
        assert base64.b64decode(entry["data_base64"]) == b'{"event_type": "adverse_event"}'

    def test_transient_failure_stops_and_reports_that_record(self) -> None:
        events = TrialEventGenerator(seed=3).stream(3)
        store = MagicMock()
        store.save.side_effect = [
            SaveOutcome.STORED,
            ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
                "TransactWriteItems",
            ),
            SaveOutcome.STORED,
        ]
        processor = BatchProcessor(store=store, quarantine=MagicMock())

        summary = processor.process([event_record(e, f"s{i}") for i, e in enumerate(events)])

        assert summary.stored == 1
        assert summary.response() == {"batchItemFailures": [{"itemIdentifier": "s1"}]}
        # The third record is not attempted; Lambda retries from s1 in order.
        assert store.save.call_count == 2

    def test_quarantine_outage_is_retried_not_dropped(self) -> None:
        quarantine = MagicMock()
        quarantine.put.side_effect = ClientError(
            {"Error": {"Code": "ServiceUnavailable", "Message": "down"}}, "PutObject"
        )
        processor = BatchProcessor(store=MagicMock(), quarantine=quarantine)

        summary = processor.process([kinesis_record(b"{bad", "7")])

        assert summary.quarantined == 0
        assert summary.response() == {"batchItemFailures": [{"itemIdentifier": "7"}]}


class TestHandler:
    def test_lambda_entry_point(
        self, fake_aws: FakeAws, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("DYNAMODB_TABLE_NAME", fake_aws.table)
        monkeypatch.setenv("QUARANTINE_BUCKET", fake_aws.bucket)
        from clintrial.config import get_settings
        from clintrial.consumer import handler as module

        get_settings.cache_clear()
        module._processor.cache_clear()
        events = TrialEventGenerator(seed=5).stream(4)
        lambda_event = {
            "Records": [event_record(e, str(i)) for i, e in enumerate(events)]
            + [kinesis_record(b"garbage", "99")]
        }

        response = module.handler(lambda_event, None)

        assert response == {"batchItemFailures": []}
        emf = [
            json.loads(line) for line in capsys.readouterr().out.splitlines() if '"_aws"' in line
        ]
        assert emf, "expected an Embedded Metric Format line"
        assert emf[-1]["EventsStored"] == 4
        assert emf[-1]["RecordsQuarantined"] == 1
        assert emf[-1]["Environment"] == "dev"
        module._processor.cache_clear()
        get_settings.cache_clear()
