"""AWS Lambda entry point for the Kinesis consumer.

Handler: ``clintrial.consumer.handler.handler``

Configuration comes from ``clintrial.config.Settings``; Terraform sets
``DYNAMODB_TABLE_NAME`` and ``QUARANTINE_BUCKET`` on the function.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

import boto3

from clintrial.config import get_settings
from clintrial.consumer.processor import BatchProcessor
from clintrial.consumer.quarantine import S3Quarantine
from clintrial.observability import MetricsClient, MetricUnit, configure_logging, get_logger
from clintrial.persistence.repository import TrialStateRepository

METRICS_NAMESPACE = "ClinTrialStream/Consumer"

configure_logging(json_output=True)
log = get_logger(__name__)


@lru_cache(maxsize=1)
def _processor() -> BatchProcessor:
    """Built once per Lambda container so boto3 clients are reused across invocations."""
    settings = get_settings()
    store = TrialStateRepository(
        client=boto3.client("dynamodb", region_name=settings.aws_region),
        table_name=settings.dynamodb_table_name,
    )
    quarantine = S3Quarantine(
        client=boto3.client("s3", region_name=settings.aws_region),
        bucket=settings.quarantine_bucket,
    )
    return BatchProcessor(store=store, quarantine=quarantine)


def handler(event: dict[str, Any], context: Any) -> dict[str, list[dict[str, str]]]:
    records = event.get("Records", [])
    summary = _processor().process(records)

    with MetricsClient(METRICS_NAMESPACE) as metrics:
        # Matches the dimension the records-quarantined alarm filters on.
        metrics.add_dimension("Environment", get_settings().app_env)
        metrics.put_metric("RecordsReceived", summary.received, MetricUnit.COUNT)
        metrics.put_metric("EventsStored", summary.stored, MetricUnit.COUNT)
        metrics.put_metric("DuplicatesSkipped", summary.duplicates, MetricUnit.COUNT)
        metrics.put_metric("RecordsQuarantined", summary.quarantined, MetricUnit.COUNT)
        metrics.put_metric("RecordsRetried", len(summary.failed_sequence_numbers), MetricUnit.COUNT)

    log.info(
        "batch_processed",
        received=summary.received,
        stored=summary.stored,
        duplicates=summary.duplicates,
        quarantined=summary.quarantined,
        retrying_from=summary.failed_sequence_numbers[:1],
    )
    return summary.response()
