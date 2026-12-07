"""Data contracts for wet-zone procurement inquiry receipts (建陶询单回执)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

# Candidate gate dispositions (候选砖门禁处置)
GATE_PASS = "GATE_PASS"
GAP_CONTINUE = "GAP_CONTINUE"
GAP_AWAIT_RULE = "GAP_AWAIT_RULE"
BANNED = "BANNED"

# Rule resolution states (规则解析状态)
RULE_ACTIVE = "ACTIVE_RULE"
RULE_CROSS_YEAR_GAP = "CROSS_YEAR_GAP"
RULE_NO_ZONE_RULE = "NO_ZONE_RULE"

# Ban ledger entry states (禁代单状态)
BAN_ENFORCED = "ENFORCED"
BAN_LIFTED = "LIFTED"

# Gate reason codes (门禁原因码)
RC_ACTIVE_RULE_PASS = "ACTIVE_RULE_PASS"
RC_ACTIVE_RULE_VIOLATION = "ACTIVE_RULE_VIOLATION"
RC_GAP_CONTINUE_VERIFIED = "GAP_CONTINUE_LAST_YEAR_VERIFIED"
RC_GAP_AWAIT_NEW_RULE = "GAP_AWAIT_NEW_RULE"
RC_NO_ZONE_RULE_PASS = "NO_ZONE_RULE_PASS"
RC_BAN_PENDING_EVIDENCE = "BAN_ENFORCED_PENDING_EVIDENCE"
RC_BAN_EVIDENCE_REJECTED = "BAN_ENFORCED_EVIDENCE_REJECTED"
RC_BAN_LIFTED_BY_EVIDENCE = "BAN_LIFTED_SUPPLEMENTARY_EVIDENCE"


def parse_iso_date(raw: str) -> date:
    """Parse a strict YYYY-MM-DD date, raising ValueError on malformed input."""
    return date.fromisoformat(raw.strip())


@dataclass(frozen=True)
class WetZoneRuleRecord:
    """Temporal wet-zone rule record with registration (arrival) time and half-open window.

    Unlike the strict half-open policy index in ``wetzone_ban_guard``, rule records may
    overlap: a late-registered record retroactively covering an inquiry date supersedes
    older records at re-review time, resolved deterministically by
    (registered_at, priority, record_id).
    """

    record_id: str
    zone: str
    min_din_grade: str
    min_barefoot: str
    max_absorption_pct: float
    effective_from: str  # inclusive YYYY-MM-DD
    effective_to: str    # exclusive YYYY-MM-DD
    registered_at: str   # YYYY-MM-DD arrival date of the record (规则记录到达日期)
    priority: int = 100

    def covers(self, inquiry_date: str) -> bool:
        """Return True when inquiry_date falls inside [effective_from, effective_to)."""
        target = parse_iso_date(inquiry_date)
        return parse_iso_date(self.effective_from) <= target < parse_iso_date(self.effective_to)

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "zone": self.zone,
            "min_din_grade": self.min_din_grade,
            "min_barefoot": self.min_barefoot,
            "max_absorption_pct": self.max_absorption_pct,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "registered_at": self.registered_at,
            "priority": self.priority,
        }


@dataclass(frozen=True)
class RuleResolution:
    """Deterministic rule resolution outcome for (zone, inquiry_date, knowledge_at)."""

    rule_state: str
    zone: str
    inquiry_date: str
    knowledge_at: str
    active_record: WetZoneRuleRecord | None
    grandfather_record: WetZoneRuleRecord | None
    diagnostics: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_state": self.rule_state,
            "zone": self.zone,
            "inquiry_date": self.inquiry_date,
            "knowledge_at": self.knowledge_at,
            "active_record_id": self.active_record.record_id if self.active_record else None,
            "grandfather_record_id": self.grandfather_record.record_id if self.grandfather_record else None,
            "diagnostics": list(self.diagnostics),
        }


@dataclass(frozen=True)
class InquiryCandidateSpec:
    """Physical spec, last-year verification evidence, and dialect fit of one candidate tile."""

    sku_id: str
    name: str
    zone: str
    din_grade: str
    barefoot_grade: str
    absorption_pct: float | None
    iso_absorption_band: str
    verified_on: str | None = None      # 去年验过的防滑/吸水率资料日期 YYYY-MM-DD
    evidence_ref: str | None = None     # 检测报告编号
    fit_score: float = 0.0              # 俗称贴合度（校准概率），仅用于过门禁后的槽位排序

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "name": self.name,
            "zone": self.zone,
            "din_grade": self.din_grade,
            "barefoot_grade": self.barefoot_grade,
            "absorption_pct": self.absorption_pct,
            "iso_absorption_band": self.iso_absorption_band,
            "verified_on": self.verified_on,
            "evidence_ref": self.evidence_ref,
            "fit_score": round(self.fit_score, 6),
        }


@dataclass(frozen=True)
class SupplementaryEvidence:
    """Supplementary re-test evidence submitted for ban-lifting re-review (补证复核资料)."""

    sku_id: str
    din_grade: str
    barefoot_grade: str
    absorption_pct: float | None
    iso_absorption_band: str
    verified_on: str
    evidence_ref: str


@dataclass(frozen=True)
class CandidateDisposition:
    """Gate outcome for one candidate tile on the receipt."""

    sku_id: str
    disposition: str
    reason_code: str
    applied_record_id: str | None
    ban_order_id: str | None
    violated_clauses: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "disposition": self.disposition,
            "reason_code": self.reason_code,
            "applied_record_id": self.applied_record_id,
            "ban_order_id": self.ban_order_id,
            "violated_clauses": list(self.violated_clauses),
        }


@dataclass(frozen=True)
class BanLedgerEntry:
    """Persistent wet-zone ban order (禁代单) surviving rule-edition withdrawal."""

    ban_order_id: str
    inquiry_id: str
    sku_id: str
    zone: str
    rule_record_id: str
    violated_clauses: tuple[str, ...]
    status: str               # ENFORCED | LIFTED
    issued_at: str
    lifted_at: str | None = None
    lift_evidence_ref: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ban_order_id": self.ban_order_id,
            "inquiry_id": self.inquiry_id,
            "sku_id": self.sku_id,
            "zone": self.zone,
            "rule_record_id": self.rule_record_id,
            "violated_clauses": list(self.violated_clauses),
            "status": self.status,
            "issued_at": self.issued_at,
            "lifted_at": self.lifted_at,
            "lift_evidence_ref": self.lift_evidence_ref,
        }


@dataclass(frozen=True)
class ReceiptSlot:
    """One purchasable recommendation slot on the receipt, reserved for gate-passing tiles."""

    slot_no: int
    sku_id: str
    name: str
    fit_score: float
    disposition: str            # GATE_PASS | GAP_CONTINUE
    applied_record_id: str | None
    purchasable: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_no": self.slot_no,
            "sku_id": self.sku_id,
            "name": self.name,
            "fit_score": round(self.fit_score, 6),
            "disposition": self.disposition,
            "applied_record_id": self.applied_record_id,
            "purchasable": self.purchasable,
        }


@dataclass(frozen=True)
class InquiryReceipt:
    """Wet-zone procurement inquiry receipt (询单回执) with purchasable recommendation slots."""

    receipt_id: str
    inquiry_id: str
    zone: str
    inquiry_date: str
    knowledge_at: str
    rule_state: str
    applied_record_id: str | None
    grandfather_record_id: str | None
    slot_limit: int
    slots: tuple[ReceiptSlot, ...]
    unfilled_slots: int
    held_candidates: tuple[CandidateDisposition, ...]
    banned_candidates: tuple[CandidateDisposition, ...]
    dispositions: tuple[CandidateDisposition, ...]
    audit_entry_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "inquiry_id": self.inquiry_id,
            "zone": self.zone,
            "inquiry_date": self.inquiry_date,
            "knowledge_at": self.knowledge_at,
            "rule_state": self.rule_state,
            "applied_record_id": self.applied_record_id,
            "grandfather_record_id": self.grandfather_record_id,
            "slot_limit": self.slot_limit,
            "slots": [s.to_dict() for s in self.slots],
            "unfilled_slots": self.unfilled_slots,
            "held_candidates": [d.to_dict() for d in self.held_candidates],
            "banned_candidates": [d.to_dict() for d in self.banned_candidates],
            "dispositions": [d.to_dict() for d in self.dispositions],
            "audit_entry_id": self.audit_entry_id,
        }


@dataclass(frozen=True)
class ReReviewReport:
    """Re-review (复核) outcome: late-rule supersession, ban lifts, and the refreshed receipt."""

    inquiry_id: str
    receipt_id: str
    previous_receipt_id: str
    knowledge_at: str
    late_arriving_record_ids: tuple[str, ...]
    superseded_record: bool
    lifted_ban_order_ids: tuple[str, ...]
    newly_enforced_ban_ids: tuple[str, ...]
    receipt: InquiryReceipt
    audit_entry_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "inquiry_id": self.inquiry_id,
            "receipt_id": self.receipt_id,
            "previous_receipt_id": self.previous_receipt_id,
            "knowledge_at": self.knowledge_at,
            "late_arriving_record_ids": list(self.late_arriving_record_ids),
            "superseded_record": self.superseded_record,
            "lifted_ban_order_ids": list(self.lifted_ban_order_ids),
            "newly_enforced_ban_ids": list(self.newly_enforced_ban_ids),
            "receipt": self.receipt.to_dict(),
            "audit_entry_id": self.audit_entry_id,
        }
