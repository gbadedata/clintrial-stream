"""TrialStateRepository against a moto DynamoDB table."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from clintrial.domain.events import (
    AdverseEvent,
    AdverseEventOutcome,
    AdverseEventSeverity,
    EnrollmentEvent,
    EnrollmentStatus,
    LabAnalyte,
    LabResult,
    SeriousnessCriterion,
)
from clintrial.domain.identifiers import PatientId, SiteId, StudyId
from clintrial.persistence.repository import SaveOutcome, TrialStateRepository
from tests.unit.conftest import FakeAws

pytestmark = pytest.mark.unit

T0 = datetime(2026, 5, 9, 12, 0, 0, tzinfo=UTC)
PATIENT = "P-10001"


def _envelope(minutes: int = 0, patient: str = PATIENT) -> dict[str, Any]:
    return {
        "study_id": StudyId("NCT04567890"),
        "site_id": SiteId("SITE-LON-001"),
        "patient_id": PatientId(patient),
        "event_timestamp": T0 + timedelta(minutes=minutes),
    }


def _ae(
    minutes: int = 0,
    severity: AdverseEventSeverity = AdverseEventSeverity.GRADE_1_MILD,
    term: str = "Headache",
    serious: bool = False,
) -> AdverseEvent:
    return AdverseEvent(
        **_envelope(minutes),
        preferred_term=term,
        severity=severity,
        is_serious=serious,
        seriousness_criteria=[SeriousnessCriterion.HOSPITALISATION] if serious else [],
        outcome=AdverseEventOutcome.RECOVERING,
        onset_date=T0 - timedelta(days=1),
    )


def _enrolment(minutes: int, status: EnrollmentStatus) -> EnrollmentEvent:
    return EnrollmentEvent(**_envelope(minutes), new_status=status)


def _lab(minutes: int, value: str) -> LabResult:
    return LabResult(
        **_envelope(minutes),
        analyte=LabAnalyte.POTASSIUM,
        value=Decimal(value),
        unit="mmol/L",
        reference_low=Decimal("3.5"),
        reference_high=Decimal("5.1"),
        specimen_collected_at=T0,
    )


@pytest.fixture
def repo(fake_aws: FakeAws) -> TrialStateRepository:
    return TrialStateRepository(client=fake_aws.dynamodb, table_name=fake_aws.table)


class TestSave:
    def test_stores_event_timelines_and_profile(self, repo: TrialStateRepository) -> None:
        event = _ae(serious=True, severity=AdverseEventSeverity.GRADE_3_SEVERE)

        assert repo.save(event) is SaveOutcome.STORED

        stored = repo.get_event(str(event.event_id))
        assert stored == event
        timeline = repo.list_patient_events(PATIENT)
        assert [item["event_id"] for item in timeline] == [str(event.event_id)]
        profile = repo.get_patient_profile(PATIENT)
        assert profile is not None
        assert profile["event_count"] == 1
        assert profile["adverse_event_count"] == 1
        assert profile["serious_adverse_event_count"] == 1
        assert profile["worst_ae_grade"] == 3
        assert profile["worst_ae_term"] == "Headache"
        assert profile["study_id"] == "NCT04567890"

    def test_same_event_twice_is_stored_once(self, repo: TrialStateRepository) -> None:
        event = _ae()

        assert repo.save(event) is SaveOutcome.STORED
        assert repo.save(event) is SaveOutcome.DUPLICATE

        profile = repo.get_patient_profile(PATIENT)
        assert profile is not None
        assert profile["event_count"] == 1
        assert profile["adverse_event_count"] == 1
        assert len(repo.list_patient_events(PATIENT)) == 1

    def test_lab_counters_track_out_of_range(self, repo: TrialStateRepository) -> None:
        repo.save(_lab(0, "4.0"))
        repo.save(_lab(1, "6.2"))

        profile = repo.get_patient_profile(PATIENT)
        assert profile is not None
        assert profile["lab_result_count"] == 2
        assert profile["out_of_range_lab_count"] == 1

    def test_timeline_is_newest_first(self, repo: TrialStateRepository) -> None:
        older, newer = _lab(0, "4.0"), _lab(30, "4.2")
        repo.save(newer)
        repo.save(older)

        timeline = repo.list_patient_events(PATIENT)
        assert [item["event_id"] for item in timeline] == [
            str(newer.event_id),
            str(older.event_id),
        ]


class TestTimestamps:
    def test_sort_keys_order_by_time_even_with_microseconds(
        self, repo: TrialStateRepository
    ) -> None:
        whole = _lab(0, "4.0")
        fraction = LabResult(
            **{**_envelope(), "event_timestamp": T0 + timedelta(microseconds=500)},
            analyte=LabAnalyte.POTASSIUM,
            value=Decimal("4.1"),
            unit="mmol/L",
            reference_low=Decimal("3.5"),
            reference_high=Decimal("5.1"),
            specimen_collected_at=T0,
        )
        repo.save(fraction)
        repo.save(whole)

        timeline = repo.list_patient_events(PATIENT)
        assert [item["event_id"] for item in timeline] == [
            str(fraction.event_id),
            str(whole.event_id),
        ]
        assert timeline[0]["event_timestamp"] == "2026-05-09T12:00:00.000500Z"


class TestForwardOnlyState:
    def test_enrolment_status_ignores_older_events(self, repo: TrialStateRepository) -> None:
        repo.save(_enrolment(10, EnrollmentStatus.RANDOMISED))
        # An older event arriving late must not roll the status back.
        repo.save(_enrolment(0, EnrollmentStatus.ENROLLED))

        profile = repo.get_patient_profile(PATIENT)
        assert profile is not None
        assert profile["enrollment_status"] == "randomised"
        assert profile["enrollment_event_count"] == 2

    def test_enrolment_status_moves_forward(self, repo: TrialStateRepository) -> None:
        repo.save(_enrolment(0, EnrollmentStatus.ENROLLED))
        repo.save(_enrolment(10, EnrollmentStatus.RANDOMISED))

        profile = repo.get_patient_profile(PATIENT)
        assert profile is not None
        assert profile["enrollment_status"] == "randomised"

    def test_worst_grade_never_decreases(self, repo: TrialStateRepository) -> None:
        repo.save(_ae(0, AdverseEventSeverity.GRADE_3_SEVERE, term="Neutropenia"))
        repo.save(_ae(5, AdverseEventSeverity.GRADE_1_MILD, term="Nausea"))

        profile = repo.get_patient_profile(PATIENT)
        assert profile is not None
        assert profile["worst_ae_grade"] == 3
        assert profile["worst_ae_term"] == "Neutropenia"
        assert profile["adverse_event_count"] == 2


class TestErrors:
    def test_non_duplicate_errors_are_raised(self) -> None:
        client = MagicMock()
        client.transact_write_items.side_effect = ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow"}},
            "TransactWriteItems",
        )
        repo = TrialStateRepository(client=client, table_name="t")

        with pytest.raises(ClientError):
            repo.save(_ae())

    def test_cancellation_for_other_reasons_is_not_a_duplicate(self) -> None:
        client = MagicMock()
        client.transact_write_items.side_effect = ClientError(
            {
                "Error": {"Code": "TransactionCanceledException", "Message": "conflict"},
                "CancellationReasons": [{"Code": "None"}, {"Code": "TransactionConflict"}],
            },
            "TransactWriteItems",
        )
        repo = TrialStateRepository(client=client, table_name="t")

        with pytest.raises(ClientError):
            repo.save(_ae())

    def test_missing_event_and_profile_return_none(self, repo: TrialStateRepository) -> None:
        assert repo.get_event("01ABSENT") is None
        assert repo.get_patient_profile("P-NOBODY") is None
