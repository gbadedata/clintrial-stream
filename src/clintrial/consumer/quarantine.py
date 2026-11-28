"""Quarantine for records that can never be processed.

A record that isn't valid JSON, or fails domain validation, will fail the same
way on every retry. Retrying it would block its shard, so instead it is written
to S3 with the reason and the original bytes, and processing moves on. Nothing
is dropped silently: every quarantined record can be inspected and replayed.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client

QUARANTINE_PREFIX = "quarantine"


class S3Quarantine:
    def __init__(self, client: S3Client, bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    def put(self, record: dict[str, Any], reason: str) -> str:
        """Write one Kinesis record and the reason it was rejected. Returns the key."""
        kinesis = record.get("kinesis", {})
        sequence = str(kinesis.get("sequenceNumber", "unknown"))
        now = datetime.now(UTC)
        key = f"{QUARANTINE_PREFIX}/dt={now:%Y-%m-%d}/{sequence}.json"
        body = {
            "reason": reason,
            "quarantined_at": now.isoformat(),
            "sequence_number": sequence,
            "partition_key": kinesis.get("partitionKey"),
            "approximate_arrival_timestamp": kinesis.get("approximateArrivalTimestamp"),
            "event_source_arn": record.get("eventSourceARN"),
            "data_base64": kinesis.get("data"),
        }
        self._client.put_object(
            Bucket=self._bucket,
            Key=key,
            Body=json.dumps(body, indent=2).encode("utf-8"),
            ContentType="application/json",
        )
        return key
