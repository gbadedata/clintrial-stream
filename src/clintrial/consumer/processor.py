"""Processes one Kinesis batch delivered to the Lambda consumer.

Three kinds of record, three treatments:

1. **Valid and stored** (or already stored): carry on. Saving is idempotent, so
   replays and retries never double count.
2. **Invalid** (bad base64, bad JSON, fails domain validation): quarantine to
   S3 with the reason and carry on. Retrying would never succeed.
3. **Transient failure** (DynamoDB throttling, S3 unavailable, anything
   unexpected): stop and report this record's sequence number in
   ``batchItemFailures``. Lambda then retries from this record onwards, so
   per-shard order is kept and nothing after it is skipped. Records already
   stored before the failure are skipped as duplicates on the retry.

Lambda is configured with ``ReportBatchItemFailures``, bisect-on-error, a retry
limit and an SQS on-failure destination (see ``infra/terraform/modules/
lambda-consumer``), so a record that keeps failing ends up in the DLQ rather
than blocking the shard forever.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from clintrial.domain.events import TRIAL_EVENT_ADAPTER, TrialEvent
from clintrial.observability import bind_correlation_id, clear_correlation_id, get_logger
from clintrial.persistence.repository import SaveOutcome

log = get_logger(__name__)


class EventStore(Protocol):
    def save(self, event: TrialEvent) -> SaveOutcome: ...


class Quarantine(Protocol):
    def put(self, record: dict[str, Any], reason: str) -> str: ...


@dataclass
class BatchSummary:
    received: int = 0
    stored: int = 0
    duplicates: int = 0
    quarantined: int = 0
    failed_sequence_numbers: list[str] = field(default_factory=list)

    def response(self) -> dict[str, list[dict[str, str]]]:
        """The partial-batch response Lambda expects."""
        return {"batchItemFailures": [{"itemIdentifier": s} for s in self.failed_sequence_numbers]}


class InvalidRecordError(ValueError):
    """The record can never be processed; quarantine it."""


def decode_record(record: dict[str, Any]) -> TrialEvent:
    """Kinesis record -> validated domain event.

    Raises:
        InvalidRecordError: with a human-readable reason.
    """
    try:
        raw = base64.b64decode(record["kinesis"]["data"], validate=True)
    except (KeyError, ValueError) as exc:
        raise InvalidRecordError(f"not decodable as base64: {exc}") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise InvalidRecordError(f"not valid UTF-8 JSON: {exc}") from exc
    try:
        return TRIAL_EVENT_ADAPTER.validate_python(payload)
    except ValueError as exc:
        # pydantic.ValidationError subclasses ValueError
        raise InvalidRecordError(f"failed domain validation: {exc}") from exc


class BatchProcessor:
    def __init__(self, store: EventStore, quarantine: Quarantine) -> None:
        self._store = store
        self._quarantine = quarantine

    def process(self, records: Iterable[dict[str, Any]]) -> BatchSummary:
        summary = BatchSummary()
        for record in records:
            summary.received += 1
            sequence = str(record.get("kinesis", {}).get("sequenceNumber", ""))
            try:
                self._process_one(record, summary)
            except Exception:
                log.exception("record_failed_will_retry", sequence_number=sequence)
                summary.failed_sequence_numbers.append(sequence)
                # Everything from here on is retried by Lambda; stop so the
                # shard's order is preserved.
                break
            finally:
                clear_correlation_id()
        return summary

    def _process_one(self, record: dict[str, Any], summary: BatchSummary) -> None:
        sequence = record.get("kinesis", {}).get("sequenceNumber")
        try:
            event = decode_record(record)
        except InvalidRecordError as exc:
            key = self._quarantine.put(record, reason=str(exc))
            summary.quarantined += 1
            log.warning("record_quarantined", sequence_number=sequence, s3_key=key)
            return

        bind_correlation_id(str(event.correlation_id))
        outcome = self._store.save(event)
        if outcome is SaveOutcome.DUPLICATE:
            summary.duplicates += 1
            log.info("duplicate_event_skipped", event_id=str(event.event_id))
        else:
            summary.stored += 1
            log.info(
                "event_stored",
                event_id=str(event.event_id),
                event_type=event.event_type,
                patient_id=str(event.patient_id),
            )
