"""Thread-safe wet-zone ban order ledger (禁代单台账) surviving rule-edition withdrawal."""

from __future__ import annotations

import hashlib
import threading
from dataclasses import replace

from ceramic_tile_query.inquiry_receipt.contracts import (
    BAN_ENFORCED,
    BAN_LIFTED,
    BanLedgerEntry,
)


class BanOrderLedger:
    """Persistent in-memory ledger of issued wet-zone ban orders.

    Issued ban orders keep blocking the original tile even when the governing gray/canary
    rule edition is withdrawn concurrently with a re-review; only a supplementary-evidence
    re-review pass lifts an enforced ban.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._entries: dict[str, BanLedgerEntry] = {}

    def _new_ban_id(self, inquiry_id: str, sku_id: str, zone: str, rule_record_id: str) -> str:
        base = hashlib.sha256(
            f"{inquiry_id}:{sku_id}:{zone}:{rule_record_id}".encode("utf-8")
        ).hexdigest()[:10].upper()
        ban_id = f"BANQ-{base}"
        revision = 1
        while ban_id in self._entries:
            revision += 1
            ban_id = f"BANQ-{base}-R{revision}"
        return ban_id

    def enforce(
        self,
        inquiry_id: str,
        sku_id: str,
        zone: str,
        rule_record_id: str,
        violated_clauses: tuple[str, ...],
        issued_at: str,
    ) -> BanLedgerEntry:
        """Issue a ban order, or refresh the enforced entry for the same (sku_id, zone)."""
        with self._lock:
            existing = self.active_ban(sku_id, zone)
            if existing is not None:
                if (
                    set(existing.violated_clauses) == set(violated_clauses)
                    and existing.rule_record_id == rule_record_id
                ):
                    return existing
                refreshed = replace(
                    existing,
                    rule_record_id=rule_record_id,
                    violated_clauses=tuple(violated_clauses),
                )
                self._entries[refreshed.ban_order_id] = refreshed
                return refreshed
            entry = BanLedgerEntry(
                ban_order_id=self._new_ban_id(inquiry_id, sku_id, zone, rule_record_id),
                inquiry_id=inquiry_id,
                sku_id=sku_id,
                zone=zone,
                rule_record_id=rule_record_id,
                violated_clauses=tuple(violated_clauses),
                status=BAN_ENFORCED,
                issued_at=issued_at,
            )
            self._entries[entry.ban_order_id] = entry
            return entry

    def active_ban(self, sku_id: str, zone: str) -> BanLedgerEntry | None:
        """Return the enforced ban entry for (sku_id, zone), if any."""
        with self._lock:
            enforced = [
                e
                for e in self._entries.values()
                if e.sku_id == sku_id and e.zone == zone and e.status == BAN_ENFORCED
            ]
        if not enforced:
            return None
        enforced.sort(key=lambda e: (e.issued_at, e.ban_order_id))
        return enforced[-1]

    def is_blocked(self, sku_id: str, zone: str) -> bool:
        """Return True while any enforced ban order blocks the tile in the zone."""
        return self.active_ban(sku_id, zone) is not None

    def lift_active_for(
        self,
        sku_id: str,
        zone: str,
        lifted_at: str,
        evidence_ref: str | None,
    ) -> BanLedgerEntry | None:
        """Lift the enforced ban for (sku_id, zone) after supplementary evidence passes."""
        with self._lock:
            entry = self.active_ban(sku_id, zone)
            if entry is None:
                return None
            lifted = replace(
                entry,
                status=BAN_LIFTED,
                lifted_at=lifted_at,
                lift_evidence_ref=evidence_ref,
            )
            self._entries[lifted.ban_order_id] = lifted
            return lifted

    def entries(self, status: str | None = None) -> list[BanLedgerEntry]:
        """List ledger entries, optionally filtered by status, in deterministic order."""
        with self._lock:
            rows = [e for e in self._entries.values() if status is None or e.status == status]
        return sorted(rows, key=lambda e: (e.issued_at, e.ban_order_id))


__all__ = ["BanOrderLedger"]
