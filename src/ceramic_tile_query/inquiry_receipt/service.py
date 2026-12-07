"""Public service facade for wet-zone procurement inquiry receipts and re-review."""

from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from ceramic_tile_query.ceramic_audit_vault.service import CeramicAuditVaultService
from ceramic_tile_query.inquiry_receipt.ban_ledger import BanOrderLedger
from ceramic_tile_query.inquiry_receipt.contracts import (
    BANNED,
    GAP_AWAIT_RULE,
    GAP_CONTINUE,
    GATE_PASS,
    RC_ACTIVE_RULE_PASS,
    RC_ACTIVE_RULE_VIOLATION,
    RC_BAN_EVIDENCE_REJECTED,
    RC_BAN_LIFTED_BY_EVIDENCE,
    RC_BAN_PENDING_EVIDENCE,
    RC_GAP_AWAIT_NEW_RULE,
    RC_GAP_CONTINUE_VERIFIED,
    RC_NO_ZONE_RULE_PASS,
    RULE_ACTIVE,
    RULE_CROSS_YEAR_GAP,
    CandidateDisposition,
    InquiryCandidateSpec,
    InquiryReceipt,
    ReReviewReport,
    ReceiptSlot,
    RuleResolution,
    SupplementaryEvidence,
    WetZoneRuleRecord,
    parse_iso_date,
)
from ceramic_tile_query.inquiry_receipt.rule_record_book import RuleRecordBook
from ceramic_tile_query.wetzone_ban_guard.contracts import WetZoneCandidateSpec, WetZonePolicy
from ceramic_tile_query.wetzone_ban_guard.wet_compliance import evaluate_wet_compliance


def _today_iso() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _record_to_policy(record: WetZoneRuleRecord) -> WetZonePolicy:
    return WetZonePolicy(
        policy_id=record.record_id,
        zone=record.zone,
        min_din_grade=record.min_din_grade,
        min_barefoot=record.min_barefoot,
        max_absorption_pct=record.max_absorption_pct,
        effective_from=record.effective_from,
        effective_to=record.effective_to,
        priority=record.priority,
    )


def evaluate_candidate_against_record(
    candidate: InquiryCandidateSpec,
    record: WetZoneRuleRecord,
) -> tuple[bool, tuple[str, ...]]:
    """Evaluate clause thresholds of one rule record against a candidate spec.

    The window selection is owned by ``RuleRecordBook``; here the record's own
    ``effective_from`` is used as eval_date so the half-open selector picks exactly this
    record and only the DIN/barefoot/absorption clauses are checked.
    """
    policy = _record_to_policy(record)
    spec = WetZoneCandidateSpec(
        query_id=f"INQ-{candidate.sku_id}",
        zone=candidate.zone,
        din_grade=candidate.din_grade,
        barefoot_grade=candidate.barefoot_grade,
        absorption_pct=candidate.absorption_pct,
        iso_absorption_band=candidate.iso_absorption_band,
        eval_date=record.effective_from,
        sku_id=candidate.sku_id,
    )
    order = evaluate_wet_compliance(
        spec,
        {record.zone: [policy]},
        (),
        edition_id="INQUIRY_RECEIPT",
        config_hash=record.record_id,
    )
    return order.allowed, order.violated_clauses


@dataclass
class _InquiryState:
    inquiry_id: str
    zone: str
    inquiry_date: str
    slot_limit: int
    candidates: list[InquiryCandidateSpec]
    knowledge_at: str
    applied_record_id: str | None
    receipt_id: str
    edition_id: str
    config_hash: str


class InquiryReceiptService:
    """Issues wet-zone procurement receipts and re-reviews them under late rule records.

    Gate order per candidate:
      1. An enforced ban order in the ledger blocks the tile regardless of rule-edition
         withdrawal; only supplementary evidence passing the current standard lifts it.
      2. With an active rule record covering the inquiry date, clause violations issue a
         persistent ban order.
      3. In a cross-year rule gap, tiles verified under the most recent expired record
         (last year's data) continue to be recommendable; all others await the new rule.
    Recommendation slots are filled exclusively by gate-passing tiles, ordered by fit
    score; banned or held tiles never backfill a slot no matter how well the dialect fits.
    """

    def __init__(self, audit_service: CeramicAuditVaultService | None = None) -> None:
        self._lock = threading.RLock()
        self.rule_book = RuleRecordBook()
        self.ban_ledger = BanOrderLedger()
        self._audit = audit_service
        self._inquiries: dict[str, _InquiryState] = {}
        self._receipt_seq = 0

    # ------------------------------------------------------------------ rule records
    @staticmethod
    def _to_record(raw: WetZoneRuleRecord | dict[str, Any]) -> WetZoneRuleRecord:
        if isinstance(raw, WetZoneRuleRecord):
            return raw
        return WetZoneRuleRecord(
            record_id=str(raw["record_id"]),
            zone=str(raw["zone"]),
            min_din_grade=str(raw["min_din_grade"]),
            min_barefoot=str(raw.get("min_barefoot", "NONE")),
            max_absorption_pct=float(raw["max_absorption_pct"]),
            effective_from=str(raw["effective_from"]),
            effective_to=str(raw["effective_to"]),
            registered_at=str(raw["registered_at"]),
            priority=int(raw.get("priority", 100)),
        )

    def seed_rule_records(self, records: Iterable[WetZoneRuleRecord | dict[str, Any]]) -> int:
        """Seed the rule record book idempotently from sample data."""
        return self.rule_book.seed(self._to_record(r) for r in records)

    def register_rule_record(
        self,
        record: WetZoneRuleRecord | dict[str, Any],
        edition_id: str = "INQUIRY_RECEIPT",
        config_hash: str = "RULE_RECORD",
        record_audit: bool = True,
    ) -> dict[str, Any]:
        """Register a (possibly late-arriving) wet-zone rule record and audit it."""
        with self._lock:
            rec = self._to_record(record)
            is_new = self.rule_book.register(rec)
            audit_id = self._record_audit(
                "RULE_RECORD_REGISTERED",
                query_id=rec.record_id,
                edition_id=edition_id,
                config_hash=config_hash,
                payload={"record": rec.to_dict(), "is_new_record": is_new},
                enabled=record_audit,
            )
            return {"record": rec.to_dict(), "is_new_record": is_new, "audit_entry_id": audit_id}

    # ------------------------------------------------------------------ audit helper
    def _record_audit(
        self,
        action: str,
        query_id: str,
        edition_id: str,
        config_hash: str,
        payload: dict[str, Any],
        enabled: bool,
    ) -> str | None:
        if not enabled or self._audit is None:
            return None
        entry = self._audit.record_inquiry_event(
            action=action,
            inquiry_id=query_id,
            payload=payload,
            edition_id=edition_id,
            config_hash=config_hash,
        )
        return entry.entry_id

    # ------------------------------------------------------------------ gate logic
    def _verified_under_grandfather(
        self,
        candidate: InquiryCandidateSpec,
        grandfather: WetZoneRuleRecord,
    ) -> bool:
        """True when last-year verified data falls inside the grandfather window and passes it."""
        if candidate.verified_on is None:
            return False
        verified_d = parse_iso_date(candidate.verified_on)
        if not (parse_iso_date(grandfather.effective_from) <= verified_d < parse_iso_date(grandfather.effective_to)):
            return False
        allowed, _ = evaluate_candidate_against_record(candidate, grandfather)
        return allowed

    def _gate_candidate(
        self,
        state: _InquiryState,
        candidate: InquiryCandidateSpec,
        resolution: RuleResolution,
        evidence_supplied: bool,
        knowledge_at: str,
        lifted_out: list[str],
        enforced_out: list[str],
    ) -> CandidateDisposition:
        zone = state.zone
        enforced = self.ban_ledger.active_ban(candidate.sku_id, zone)

        if enforced is not None:
            if not evidence_supplied:
                # 已签发的禁代单照常拦住原砖（灰度规则撤回也不例外），直到补证复核通过
                return CandidateDisposition(
                    sku_id=candidate.sku_id,
                    disposition=BANNED,
                    reason_code=RC_BAN_PENDING_EVIDENCE,
                    applied_record_id=enforced.rule_record_id,
                    ban_order_id=enforced.ban_order_id,
                    violated_clauses=enforced.violated_clauses,
                )
            standard = resolution.active_record or resolution.grandfather_record
            if standard is not None:
                allowed, _ = evaluate_candidate_against_record(candidate, standard)
                if allowed:
                    lifted = self.ban_ledger.lift_active_for(
                        candidate.sku_id,
                        zone,
                        lifted_at=knowledge_at,
                        evidence_ref=candidate.evidence_ref,
                    )
                    if lifted is not None:
                        lifted_out.append(lifted.ban_order_id)
                    return CandidateDisposition(
                        sku_id=candidate.sku_id,
                        disposition=GATE_PASS,
                        reason_code=RC_BAN_LIFTED_BY_EVIDENCE,
                        applied_record_id=standard.record_id,
                        ban_order_id=None,
                    )
            return CandidateDisposition(
                sku_id=candidate.sku_id,
                disposition=BANNED,
                reason_code=RC_BAN_EVIDENCE_REJECTED,
                applied_record_id=enforced.rule_record_id,
                ban_order_id=enforced.ban_order_id,
                violated_clauses=enforced.violated_clauses,
            )

        if resolution.rule_state == RULE_ACTIVE and resolution.active_record is not None:
            record = resolution.active_record
            allowed, clauses = evaluate_candidate_against_record(candidate, record)
            if allowed:
                return CandidateDisposition(
                    sku_id=candidate.sku_id,
                    disposition=GATE_PASS,
                    reason_code=RC_ACTIVE_RULE_PASS,
                    applied_record_id=record.record_id,
                    ban_order_id=None,
                )
            entry = self.ban_ledger.enforce(
                inquiry_id=state.inquiry_id,
                sku_id=candidate.sku_id,
                zone=zone,
                rule_record_id=record.record_id,
                violated_clauses=clauses,
                issued_at=knowledge_at,
            )
            enforced_out.append(entry.ban_order_id)
            return CandidateDisposition(
                sku_id=candidate.sku_id,
                disposition=BANNED,
                reason_code=RC_ACTIVE_RULE_VIOLATION,
                applied_record_id=record.record_id,
                ban_order_id=entry.ban_order_id,
                violated_clauses=clauses,
            )

        if resolution.rule_state == RULE_CROSS_YEAR_GAP:
            grandfather = resolution.grandfather_record
            if grandfather is not None and self._verified_under_grandfather(candidate, grandfather):
                return CandidateDisposition(
                    sku_id=candidate.sku_id,
                    disposition=GAP_CONTINUE,
                    reason_code=RC_GAP_CONTINUE_VERIFIED,
                    applied_record_id=grandfather.record_id,
                    ban_order_id=None,
                )
            return CandidateDisposition(
                sku_id=candidate.sku_id,
                disposition=GAP_AWAIT_RULE,
                reason_code=RC_GAP_AWAIT_NEW_RULE,
                applied_record_id=grandfather.record_id if grandfather else None,
                ban_order_id=None,
            )

        return CandidateDisposition(
            sku_id=candidate.sku_id,
            disposition=GATE_PASS,
            reason_code=RC_NO_ZONE_RULE_PASS,
            applied_record_id=None,
            ban_order_id=None,
        )

    # ------------------------------------------------------------------ receipt assembly
    def _next_receipt_id(self, inquiry_id: str) -> str:
        self._receipt_seq += 1
        return f"RCPT-{inquiry_id}-{self._receipt_seq:04d}"

    def _assemble_receipt(
        self,
        state: _InquiryState,
        resolution: RuleResolution,
        dispositions: tuple[CandidateDisposition, ...],
        audit_entry_id: str | None,
    ) -> InquiryReceipt:
        by_sku = {d.sku_id: d for d in dispositions}
        passing = [
            c
            for c in state.candidates
            if by_sku[c.sku_id].disposition in (GATE_PASS, GAP_CONTINUE)
        ]
        # 推荐名额只给过门禁的砖：俗称再贴合（fit_score 再高）的未过门禁砖也不得挤占
        passing.sort(key=lambda c: (-c.fit_score, c.sku_id))
        slots = tuple(
            ReceiptSlot(
                slot_no=idx + 1,
                sku_id=cand.sku_id,
                name=cand.name,
                fit_score=cand.fit_score,
                disposition=by_sku[cand.sku_id].disposition,
                applied_record_id=by_sku[cand.sku_id].applied_record_id,
            )
            for idx, cand in enumerate(passing[: state.slot_limit])
        )
        return InquiryReceipt(
            receipt_id=state.receipt_id,
            inquiry_id=state.inquiry_id,
            zone=state.zone,
            inquiry_date=state.inquiry_date,
            knowledge_at=state.knowledge_at,
            rule_state=resolution.rule_state,
            applied_record_id=resolution.active_record.record_id if resolution.active_record else None,
            grandfather_record_id=(
                resolution.grandfather_record.record_id if resolution.grandfather_record else None
            ),
            slot_limit=state.slot_limit,
            slots=slots,
            unfilled_slots=state.slot_limit - len(slots),
            held_candidates=tuple(d for d in dispositions if d.disposition == GAP_AWAIT_RULE),
            banned_candidates=tuple(d for d in dispositions if d.disposition == BANNED),
            dispositions=dispositions,
            audit_entry_id=audit_entry_id,
        )

    # ------------------------------------------------------------------ public API
    def issue_receipt(
        self,
        inquiry_id: str,
        zone: str,
        inquiry_date: str,
        candidates: Sequence[InquiryCandidateSpec],
        slot_limit: int = 3,
        knowledge_at: str | None = None,
        edition_id: str = "INQUIRY_RECEIPT",
        config_hash: str = "RULE_RECORD",
        record_audit: bool = True,
    ) -> InquiryReceipt:
        """Issue a purchasable wet-zone selection receipt for an inquiry (询单回执)."""
        if slot_limit < 1:
            raise ValueError(f"INVALID_SLOT_LIMIT: {slot_limit}")
        with self._lock:
            knowledge = knowledge_at or _today_iso()
            resolution = self.rule_book.resolve(zone, inquiry_date, knowledge)
            state = _InquiryState(
                inquiry_id=inquiry_id,
                zone=zone,
                inquiry_date=inquiry_date,
                slot_limit=slot_limit,
                candidates=list(candidates),
                knowledge_at=knowledge,
                applied_record_id=(
                    resolution.active_record.record_id if resolution.active_record else None
                ),
                receipt_id=self._next_receipt_id(inquiry_id),
                edition_id=edition_id,
                config_hash=config_hash,
            )
            lifted: list[str] = []
            enforced: list[str] = []
            dispositions = tuple(
                self._gate_candidate(state, cand, resolution, False, knowledge, lifted, enforced)
                for cand in state.candidates
            )
            receipt = self._assemble_receipt(state, resolution, dispositions, audit_entry_id=None)
            self._inquiries[inquiry_id] = state
            audit_id = self._record_audit(
                "RECEIPT_ISSUED",
                query_id=inquiry_id,
                edition_id=edition_id,
                config_hash=config_hash,
                payload={
                    "receipt": receipt.to_dict(),
                    "newly_enforced_ban_ids": enforced,
                    "candidates": [c.to_dict() for c in state.candidates],
                },
                enabled=record_audit,
            )
            if audit_id is not None:
                receipt = replace(receipt, audit_entry_id=audit_id)
            return receipt

    def re_review(
        self,
        inquiry_id: str,
        supplementary_evidence: Sequence[SupplementaryEvidence | dict[str, Any]] = (),
        knowledge_at: str | None = None,
        record_audit: bool = True,
    ) -> ReReviewReport:
        """Re-review an inquiry under currently known rule records (复核).

        Late-arriving records registered after the original receipt that cover the
        original inquiry date supersede the old rule: candidates are re-gated under the
        new record and may not be waved through on the old one. Enforced ban orders keep
        blocking unless supplementary evidence passes the current standard.
        """
        with self._lock:
            if inquiry_id not in self._inquiries:
                raise KeyError(f"UNKNOWN_INQUIRY_ID: {inquiry_id}")
            state = self._inquiries[inquiry_id]
            knowledge = knowledge_at or _today_iso()

            evidence_map: dict[str, SupplementaryEvidence] = {}
            for raw in supplementary_evidence:
                ev = raw if isinstance(raw, SupplementaryEvidence) else SupplementaryEvidence(
                    sku_id=str(raw["sku_id"]),
                    din_grade=str(raw["din_grade"]),
                    barefoot_grade=str(raw.get("barefoot_grade", "NONE")),
                    absorption_pct=(
                        float(raw["absorption_pct"]) if raw.get("absorption_pct") is not None else None
                    ),
                    iso_absorption_band=str(raw.get("iso_absorption_band", "UNKNOWN")),
                    verified_on=str(raw["verified_on"]),
                    evidence_ref=str(raw.get("evidence_ref", "")),
                )
                evidence_map[ev.sku_id] = ev

            if evidence_map:
                state.candidates = [
                    replace(
                        cand,
                        din_grade=evidence_map[cand.sku_id].din_grade,
                        barefoot_grade=evidence_map[cand.sku_id].barefoot_grade,
                        absorption_pct=evidence_map[cand.sku_id].absorption_pct,
                        iso_absorption_band=evidence_map[cand.sku_id].iso_absorption_band,
                        verified_on=evidence_map[cand.sku_id].verified_on,
                        evidence_ref=evidence_map[cand.sku_id].evidence_ref,
                    )
                    if cand.sku_id in evidence_map
                    else cand
                    for cand in state.candidates
                ]

            resolution = self.rule_book.resolve(state.zone, state.inquiry_date, knowledge)
            late_records = self.rule_book.late_arriving_covering(
                state.zone,
                state.inquiry_date,
                since_knowledge=state.knowledge_at,
                until_knowledge=knowledge,
            )
            active_id = resolution.active_record.record_id if resolution.active_record else None
            superseded = bool(late_records) and active_id is not None and active_id != state.applied_record_id

            lifted: list[str] = []
            enforced: list[str] = []
            dispositions = tuple(
                self._gate_candidate(
                    state,
                    cand,
                    resolution,
                    evidence_supplied=cand.sku_id in evidence_map,
                    knowledge_at=knowledge,
                    lifted_out=lifted,
                    enforced_out=enforced,
                )
                for cand in state.candidates
            )

            previous_receipt_id = state.receipt_id
            state.receipt_id = self._next_receipt_id(inquiry_id)
            state.knowledge_at = knowledge
            if active_id is not None:
                state.applied_record_id = active_id
            receipt = self._assemble_receipt(state, resolution, dispositions, audit_entry_id=None)

            report = ReReviewReport(
                inquiry_id=inquiry_id,
                receipt_id=state.receipt_id,
                previous_receipt_id=previous_receipt_id,
                knowledge_at=knowledge,
                late_arriving_record_ids=tuple(r.record_id for r in late_records),
                superseded_record=superseded,
                lifted_ban_order_ids=tuple(lifted),
                newly_enforced_ban_ids=tuple(enforced),
                receipt=receipt,
                audit_entry_id=None,
            )
            audit_id = self._record_audit(
                "RECEIPT_RE_REVIEWED",
                query_id=inquiry_id,
                edition_id=state.edition_id,
                config_hash=state.config_hash,
                payload={"re_review": report.to_dict()},
                enabled=record_audit,
            )
            if audit_id is not None:
                receipt = replace(receipt, audit_entry_id=audit_id)
                report = replace(report, receipt=receipt, audit_entry_id=audit_id)
            return report

    def get_receipt(self, inquiry_id: str) -> InquiryReceipt:
        """Re-assemble the latest receipt snapshot for an inquiry."""
        with self._lock:
            if inquiry_id not in self._inquiries:
                raise KeyError(f"UNKNOWN_INQUIRY_ID: {inquiry_id}")
            state = self._inquiries[inquiry_id]
            resolution = self.rule_book.resolve(state.zone, state.inquiry_date, state.knowledge_at)
            lifted: list[str] = []
            enforced: list[str] = []
            dispositions = tuple(
                self._gate_candidate(state, cand, resolution, False, state.knowledge_at, lifted, enforced)
                for cand in state.candidates
            )
            return self._assemble_receipt(state, resolution, dispositions, audit_entry_id=None)

    def list_ban_orders(self, status: str | None = None) -> list[dict[str, Any]]:
        """List ban ledger entries for inspection (禁代单台账)."""
        return [e.to_dict() for e in self.ban_ledger.entries(status=status)]


__all__ = [
    "InquiryReceiptService",
    "evaluate_candidate_against_record",
]
