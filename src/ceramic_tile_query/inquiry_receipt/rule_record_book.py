"""Temporal wet-zone rule record registry with cross-year gap and late-record resolution."""

from __future__ import annotations

import threading
from typing import Iterable

from ceramic_tile_query.inquiry_receipt.contracts import (
    RULE_ACTIVE,
    RULE_CROSS_YEAR_GAP,
    RULE_NO_ZONE_RULE,
    RuleResolution,
    WetZoneRuleRecord,
    parse_iso_date,
)


class RuleRecordBook:
    """Thread-safe registry of wet-zone rule records keyed by arrival (registered_at).

    Resolution semantics:
      - Only records with ``registered_at <= knowledge_at`` are visible (knowledge cutoff).
      - Among visible records covering the inquiry date, the latest-registered record wins
        (tie-broken by priority then record_id), so a late-arriving record that
        retroactively covers the inquiry date supersedes older ones at re-review.
      - When no visible record covers the inquiry date but expired records exist, the most
        recently expired record becomes the grandfather standard for the cross-year gap.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._records: dict[str, WetZoneRuleRecord] = {}

    def register(self, record: WetZoneRuleRecord) -> bool:
        """Register a rule record; returns True when it is a new record_id."""
        self._validate(record)
        with self._lock:
            is_new = record.record_id not in self._records
            self._records[record.record_id] = record
            return is_new

    def seed(self, records: Iterable[WetZoneRuleRecord]) -> int:
        """Seed multiple records idempotently; returns count of newly added records."""
        added = 0
        for record in records:
            if self.register(record):
                added += 1
        return added

    @staticmethod
    def _validate(record: WetZoneRuleRecord) -> None:
        start = parse_iso_date(record.effective_from)
        end = parse_iso_date(record.effective_to)
        if end <= start:
            raise ValueError(
                f"INVALID_RULE_WINDOW: [{record.effective_from}, {record.effective_to}) for {record.record_id}"
            )
        parse_iso_date(record.registered_at)

    def list_records(self, zone: str | None = None) -> list[WetZoneRuleRecord]:
        """List registered records, optionally filtered by zone, in deterministic order."""
        with self._lock:
            records = [r for r in self._records.values() if zone is None or r.zone == zone]
        return sorted(records, key=lambda r: (r.zone, r.effective_from, r.record_id))

    def resolve(self, zone: str, inquiry_date: str, knowledge_at: str) -> RuleResolution:
        """Resolve the governing rule record for an inquiry date at a knowledge cutoff."""
        knowledge_d = parse_iso_date(knowledge_at)
        inquiry_d = parse_iso_date(inquiry_date)
        with self._lock:
            known = [
                r
                for r in self._records.values()
                if r.zone == zone and parse_iso_date(r.registered_at) <= knowledge_d
            ]

        if not known:
            return RuleResolution(
                rule_state=RULE_NO_ZONE_RULE,
                zone=zone,
                inquiry_date=inquiry_date,
                knowledge_at=knowledge_at,
                active_record=None,
                grandfather_record=None,
                diagnostics=("NO_ZONE_RULE_RECORDS",),
            )

        covering = [r for r in known if r.covers(inquiry_date)]
        if covering:
            covering.sort(
                key=lambda r: (parse_iso_date(r.registered_at), r.priority, r.record_id),
                reverse=True,
            )
            return RuleResolution(
                rule_state=RULE_ACTIVE,
                zone=zone,
                inquiry_date=inquiry_date,
                knowledge_at=knowledge_at,
                active_record=covering[0],
                grandfather_record=None,
            )

        expired = [r for r in known if parse_iso_date(r.effective_to) <= inquiry_d]
        grandfather: WetZoneRuleRecord | None = None
        if expired:
            expired.sort(
                key=lambda r: (parse_iso_date(r.effective_to), r.priority, r.record_id),
                reverse=True,
            )
            grandfather = expired[0]
        return RuleResolution(
            rule_state=RULE_CROSS_YEAR_GAP,
            zone=zone,
            inquiry_date=inquiry_date,
            knowledge_at=knowledge_at,
            active_record=None,
            grandfather_record=grandfather,
            diagnostics=("CROSS_YEAR_RULE_GAP",),
        )

    def late_arriving_covering(
        self,
        zone: str,
        inquiry_date: str,
        since_knowledge: str,
        until_knowledge: str,
    ) -> tuple[WetZoneRuleRecord, ...]:
        """Records registered in (since_knowledge, until_knowledge] that cover inquiry_date."""
        since_d = parse_iso_date(since_knowledge)
        until_d = parse_iso_date(until_knowledge)
        with self._lock:
            late = [
                r
                for r in self._records.values()
                if r.zone == zone
                and since_d < parse_iso_date(r.registered_at) <= until_d
                and r.covers(inquiry_date)
            ]
        late.sort(key=lambda r: (parse_iso_date(r.registered_at), r.priority, r.record_id))
        return tuple(late)


__all__ = ["RuleRecordBook"]
