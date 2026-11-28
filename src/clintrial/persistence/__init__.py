"""Persistence - the DynamoDB single-table state store (see ADR-002)."""

from clintrial.persistence.repository import SaveOutcome, TrialStateRepository

__all__ = ["SaveOutcome", "TrialStateRepository"]
