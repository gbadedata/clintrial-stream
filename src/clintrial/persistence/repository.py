"""DynamoDB single-table repository for trial state.

Key design (ADR-002):

| Item              | PK                     | SK                                   |
|-------------------|------------------------|--------------------------------------|
| Canonical event   | ``EVENT#<event_id>``   | ``EVENT#<event_id>``                 |
| Patient timeline  | ``PATIENT#<patient>``  | ``EVENT#<iso_timestamp>#<event_id>`` |
| Study timeline    | ``STUDY#<study>``      | ``EVENT#<iso_timestamp>#<event_id>`` |
| Patient profile   | ``PATIENT#<patient>``  | ``PROFILE``                          |

Newest-first listing is a ``Query`` with ``ScanIndexForward=False``. Timestamps
are written as fixed-width UTC strings (microsecond precision), which sort
lexicographically in time order, so no reversed timestamp is needed and the
keys stay readable.

Idempotency: the canonical event item, both timeline items and the profile
counters are written in ONE ``TransactWriteItems`` call, guarded by
``attribute_not_exists(PK)`` on the canonical item. A replayed event (Lambda
retry, stream replay) cancels the whole transaction, so counters are never
incremented twice.

Order-sensitive state (latest enrolment status, worst adverse-event grade) is
written by separate conditional updates that only move forward. They are
idempotent on their own, so they are applied even when the event turns out to
be a duplicate - which repairs state if a previous attempt stored the event
but failed before these updates ran.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from botocore.exceptions import ClientError

from clintrial.domain.events import (
    AdverseEvent,
    AdverseEventSeverity,
    EnrollmentEvent,
    LabResult,
    TrialEvent,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.client import DynamoDBClient

# Numeric rank for CTCAE grades, so "worst grade so far" is a numeric comparison.
_GRADE_RANK: dict[str, int] = {
    AdverseEventSeverity.GRADE_1_MILD.value: 1,
    AdverseEventSeverity.GRADE_2_MODERATE.value: 2,
    AdverseEventSeverity.GRADE_3_SEVERE.value: 3,
    AdverseEventSeverity.GRADE_4_LIFE_THREATENING.value: 4,
    AdverseEventSeverity.GRADE_5_DEATH.value: 5,
}


class SaveOutcome(StrEnum):
    """Result of saving one event."""

    STORED = "stored"
    DUPLICATE = "duplicate"


def event_pk(event_id: str) -> str:
    return f"EVENT#{event_id}"


def patient_pk(patient_id: str) -> str:
    return f"PATIENT#{patient_id}"


def study_pk(study_id: str) -> str:
    return f"STUDY#{study_id}"


def sortable_timestamp(value: datetime) -> str:
    """Fixed-width UTC timestamp, so string order is time order.

    ``isoformat()`` drops the microseconds when they are zero, which makes the
    width vary; DynamoDB compares sort keys and conditions as strings.
    """
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def timeline_sk(event: TrialEvent) -> str:
    return f"EVENT#{sortable_timestamp(event.event_timestamp)}#{event.event_id}"


PROFILE_SK = "PROFILE"


def _s(value: str) -> dict[str, str]:
    return {"S": value}


def _n(value: int) -> dict[str, str]:
    return {"N": str(value)}


class TrialStateRepository:
    """Writes trial events and patient state to the single DynamoDB table."""

    def __init__(self, client: DynamoDBClient, table_name: str) -> None:
        self._client = client
        self._table = table_name

    # -------------------------------------------------------------------------
    # Writes
    # -------------------------------------------------------------------------
    def save(self, event: TrialEvent) -> SaveOutcome:
        """Store an event exactly once and update the patient's state.

        Raises:
            botocore.exceptions.ClientError: for anything other than a
                duplicate (throttling, permissions, service errors). The caller
                decides whether to retry.
        """
        outcome = self._write_event_transaction(event)
        self._apply_forward_only_updates(event)
        return outcome

    def _write_event_transaction(self, event: TrialEvent) -> SaveOutcome:
        payload = event.model_dump_json()
        timestamp = sortable_timestamp(event.event_timestamp)
        common: dict[str, dict[str, str]] = {
            "event_id": _s(str(event.event_id)),
            "event_type": _s(event.event_type),
            "event_timestamp": _s(timestamp),
            "study_id": _s(str(event.study_id)),
            "site_id": _s(str(event.site_id)),
            "patient_id": _s(str(event.patient_id)),
            "correlation_id": _s(str(event.correlation_id)),
        }
        canonical = {
            "PK": _s(event_pk(str(event.event_id))),
            "SK": _s(event_pk(str(event.event_id))),
            "item_type": _s("event"),
            "payload": _s(payload),
            **common,
        }
        patient_timeline = {
            "PK": _s(patient_pk(str(event.patient_id))),
            "SK": _s(timeline_sk(event)),
            "item_type": _s("patient_event"),
            "summary": _s(json.dumps(_summary(event), sort_keys=True)),
            **common,
        }
        study_timeline = {
            "PK": _s(study_pk(str(event.study_id))),
            "SK": _s(timeline_sk(event)),
            "item_type": _s("study_event"),
            "summary": _s(json.dumps(_summary(event), sort_keys=True)),
            **common,
        }

        counter_names, counter_values = _profile_counters(event)
        add_clause = ", ".join(f"#{name} :{name}" for name in counter_names)
        names = {f"#{name}": name for name in counter_names}
        names["#study_id"] = "study_id"
        names["#site_id"] = "site_id"
        names["#item_type"] = "item_type"
        values: dict[str, Any] = {f":{name}": _n(v) for name, v in counter_values.items()}
        values[":study_id"] = _s(str(event.study_id))
        values[":site_id"] = _s(str(event.site_id))
        values[":item_type"] = _s("patient_profile")

        try:
            self._client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": self._table,
                            "Item": canonical,
                            "ConditionExpression": "attribute_not_exists(PK)",
                        }
                    },
                    {"Put": {"TableName": self._table, "Item": patient_timeline}},
                    {"Put": {"TableName": self._table, "Item": study_timeline}},
                    {
                        "Update": {
                            "TableName": self._table,
                            "Key": {
                                "PK": _s(patient_pk(str(event.patient_id))),
                                "SK": _s(PROFILE_SK),
                            },
                            "UpdateExpression": (
                                "SET #study_id = :study_id, #site_id = :site_id, "
                                f"#item_type = :item_type ADD {add_clause}"
                            ),
                            "ExpressionAttributeNames": names,
                            "ExpressionAttributeValues": values,
                        }
                    },
                ]
            )
        except ClientError as exc:
            if _is_duplicate(exc):
                return SaveOutcome.DUPLICATE
            raise
        return SaveOutcome.STORED

    def _apply_forward_only_updates(self, event: TrialEvent) -> None:
        key = {"PK": _s(patient_pk(str(event.patient_id))), "SK": _s(PROFILE_SK)}
        timestamp = sortable_timestamp(event.event_timestamp)

        if isinstance(event, EnrollmentEvent):
            # Only move the status forward in clinical time; an older event
            # arriving late (or replayed) must not overwrite a newer status.
            self._conditional_update(
                key=key,
                update="SET enrollment_status = :status, enrollment_status_at = :ts",
                condition="attribute_not_exists(enrollment_status_at) "
                "OR enrollment_status_at <= :ts",
                values={":status": _s(str(event.new_status)), ":ts": _s(timestamp)},
            )

        if isinstance(event, AdverseEvent):
            rank = _GRADE_RANK[str(event.severity)]
            self._conditional_update(
                key=key,
                update="SET worst_ae_grade = :rank, worst_ae_term = :term",
                condition="attribute_not_exists(worst_ae_grade) OR worst_ae_grade < :rank",
                values={":rank": _n(rank), ":term": _s(event.preferred_term)},
            )

    def _conditional_update(
        self,
        *,
        key: dict[str, Any],
        update: str,
        condition: str,
        values: dict[str, Any],
    ) -> None:
        try:
            self._client.update_item(
                TableName=self._table,
                Key=key,
                UpdateExpression=update,
                ConditionExpression=condition,
                ExpressionAttributeValues=values,
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise

    # -------------------------------------------------------------------------
    # Reads (used by tests now, and by the planned read API)
    # -------------------------------------------------------------------------
    def get_patient_profile(self, patient_id: str) -> dict[str, Any] | None:
        response = self._client.get_item(
            TableName=self._table,
            Key={"PK": _s(patient_pk(patient_id)), "SK": _s(PROFILE_SK)},
            ConsistentRead=True,
        )
        item = response.get("Item")
        return _plain(item) if item else None

    def get_event(self, event_id: str) -> TrialEvent | None:
        from clintrial.domain.events import TRIAL_EVENT_ADAPTER

        response = self._client.get_item(
            TableName=self._table,
            Key={"PK": _s(event_pk(event_id)), "SK": _s(event_pk(event_id))},
            ConsistentRead=True,
        )
        item = response.get("Item")
        if not item:
            return None
        return TRIAL_EVENT_ADAPTER.validate_json(item["payload"]["S"])

    def list_patient_events(self, patient_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """Newest first."""
        response = self._client.query(
            TableName=self._table,
            KeyConditionExpression="PK = :pk AND begins_with(SK, :prefix)",
            ExpressionAttributeValues={
                ":pk": _s(patient_pk(patient_id)),
                ":prefix": _s("EVENT#"),
            },
            ScanIndexForward=False,
            Limit=limit,
            ConsistentRead=True,
        )
        return [_plain(item) for item in response.get("Items", [])]


# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------
def _is_duplicate(exc: ClientError) -> bool:
    """True if a transaction was cancelled only because the event already exists."""
    error = exc.response.get("Error", {})
    if error.get("Code") != "TransactionCanceledException":
        return False
    codes = [reason.get("Code") for reason in exc.response.get("CancellationReasons", [])]
    if not codes:
        # Some SDK paths only put the reasons in the message.
        return "ConditionalCheckFailed" in str(error.get("Message", ""))
    # Only the first item (the canonical event Put) carries a condition.
    return codes[0] == "ConditionalCheckFailed" and all(c in (None, "None") for c in codes[1:])


def _profile_counters(event: TrialEvent) -> tuple[list[str], dict[str, int]]:
    counters: dict[str, int] = {"event_count": 1}
    if isinstance(event, AdverseEvent):
        counters["adverse_event_count"] = 1
        if event.is_serious:
            counters["serious_adverse_event_count"] = 1
    elif isinstance(event, LabResult):
        counters["lab_result_count"] = 1
        if event.is_out_of_range:
            counters["out_of_range_lab_count"] = 1
    elif isinstance(event, EnrollmentEvent):
        counters["enrollment_event_count"] = 1
    return list(counters), counters


def _summary(event: TrialEvent) -> dict[str, Any]:
    """Small, display-ready view of an event for timeline items."""
    if isinstance(event, AdverseEvent):
        return {
            "preferred_term": event.preferred_term,
            "severity": str(event.severity),
            "is_serious": event.is_serious,
            "outcome": str(event.outcome),
        }
    if isinstance(event, LabResult):
        return {
            "analyte": str(event.analyte),
            "value": str(event.value),
            "unit": event.unit,
            "out_of_range": event.is_out_of_range,
        }
    return {
        "new_status": str(event.new_status),
        "previous_status": str(event.previous_status) if event.previous_status else None,
    }


def _plain(item: dict[str, Any]) -> dict[str, Any]:
    """Convert a low-level DynamoDB item to plain Python values."""
    out: dict[str, Any] = {}
    for key, typed in item.items():
        if "S" in typed:
            out[key] = typed["S"]
        elif "N" in typed:
            out[key] = int(typed["N"])
        elif "BOOL" in typed:
            out[key] = typed["BOOL"]
        else:
            out[key] = typed
    return out
