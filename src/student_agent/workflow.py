"""L3A multi-agent workflow: coordinator -> specialist agents -> verifier.

Every fact comes from MCP evidence fetched through ``ResilientGateway``; the customer message is
only used to route the case (which specialist to ask), never as a source of amounts or dates.

Agents and the only tools each may call:
- order-agent:    get_order, get_order_items
- payment-agent:  get_payments
- shipment-agent: get_shipment
- refund-agent:   get_refunds
- policy-agent:   get_policy
- coordinator / verifier: no tools
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

AGENT_TOOLS = {
    "order-agent": {"get_order", "get_order_items"},
    "payment-agent": {"get_payments"},
    "shipment-agent": {"get_shipment"},
    "refund-agent": {"get_refunds"},
    "policy-agent": {"get_policy"},
}

CONFIDENCE_HIGH = 0.92  # deterministic rule over complete evidence
CONFIDENCE_CONFLICT = 0.85  # sources disagreed; resolved by the data_sources policy
CONFIDENCE_NOT_FOUND = 0.4  # absence of the order is itself the evidence
CONFIDENCE_DEGRADED = 0.2  # a source stayed unreachable: we cannot conclude

MONEY_EPS = 0.01
DELIVERY_WORDS = re.compile(
    r"late|promised date|never received|not received|arrived|deliver|package|shipping", re.I)
PAYMENT_WORDS = re.compile(r"charg|payment|amount|twice|double|paid more", re.I)


# --- small helpers ---------------------------------------------------------------------------
def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)


def _money(value: float) -> float:
    return round(value + 0.0, 2)


class SourceUnavailable(Exception):
    """A required tool failed after the gateway's retries; the case must be downgraded."""

    def __init__(self, tool: str, kind: str) -> None:
        super().__init__(f"{tool}: {kind}")
        self.tool = tool
        self.kind = kind


@dataclass
class Finding:
    """What the coordinator assembles from specialist handoffs before verification."""

    primary_issue: str
    case_status: str
    confidence: float
    causes: list[str]
    parties: list[dict[str, Any]] = field(default_factory=list)
    refund_lines: list[dict[str, Any]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    cited: list[str] = field(default_factory=list)  # evidence refs that support the finding
    entities: dict[str, list[str]] = field(default_factory=dict)
    conflicts: list[dict[str, Any]] = field(default_factory=list)


class CaseRun:
    """Per-case context: trace helpers and the evidence actually received in this case."""

    def __init__(self, case: dict[str, Any], gateway: ResilientGateway,
                 trace: TraceWriter) -> None:
        self.case = case
        self.cid = case["case_id"]
        self.gateway = gateway
        self.trace = trace
        self.received: set[str] = set()  # refs issued by the server for THIS case
        self.policy_refs: list[str] = []  # get_policy evidence applied in this case

    # trace -----------------------------------------------------------------------------------
    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.cid, event_type="task_assigned", actor="coordinator",
                        target=agent, decision_code=code)

    def handoff(self, agent: str, code: str, refs: list[str] | None = None) -> None:
        self.trace.emit(case_id=self.cid, event_type="handoff", actor=agent,
                        target="coordinator", decision_code=code, evidence_refs=refs or None)

    # MCP -------------------------------------------------------------------------------------
    async def fetch(self, agent: str, tool: str, **args: str) -> dict[str, Any]:
        """Call one tool on behalf of ``agent``; raise SourceUnavailable instead of guessing."""
        if tool not in AGENT_TOOLS[agent]:
            raise PermissionError(f"{agent} may not call {tool}")
        outcome = await self.gateway.try_call(tool, case_id=self.cid, **args)
        if not outcome.ok or outcome.evidence is None:
            self.handoff(agent, f"TOOL_FAILED_{str(outcome.error_kind).upper()}")
            raise SourceUnavailable(tool, str(outcome.error_kind))
        evidence = outcome.evidence
        ref = evidence["evidence_ref"]
        self.received.add(ref)
        self.trace.emit(case_id=self.cid, event_type="tool_result_consumed", actor=agent,
                        tool_name=tool, evidence_refs=[ref])
        return evidence

    async def policy(self, topic: str) -> dict[str, Any]:
        self.assign("policy-agent", f"GET_POLICY_{topic.upper()}")
        evidence = await self.fetch("policy-agent", "get_policy", topic=topic)
        self.policy_refs.append(evidence["evidence_ref"])
        self.handoff("policy-agent", f"POLICY_{topic.upper()}", [evidence["evidence_ref"]])
        return evidence


def _intent(message: str) -> str:
    """Coordinator's routing hint from the complaint text (rules, no LLM)."""
    if DELIVERY_WORDS.search(message):
        return "delivery"
    if PAYMENT_WORDS.search(message):
        return "payment"
    return "unknown"


# --- specialists ------------------------------------------------------------------------------
async def _refund_branch(run: CaseRun, order_ev: dict[str, Any], refunds_ev: dict[str, Any],
                         order_id: str) -> Finding:
    """refund_pending / refund_failed from the refund records and the refund_sla policy."""
    refunds = refunds_ev["data"]["refunds"]
    sla_ev = await run.policy("refund_sla")
    cited = [order_ev["evidence_ref"], refunds_ev["evidence_ref"], sla_ev["evidence_ref"]]
    failed = [r for r in refunds if r.get("status") == "failed"]
    refs_pay = sorted({r["payment_reference"] for r in refunds if r.get("payment_reference")})
    entities = {"order_ids": [order_id], "payment_references": refs_pay}
    if failed:
        lines = [{"reason_code": "REFUND_REISSUE", "amount_brl": _money(r["amount"]),
                  "entity_id": r["refund_id"]} for r in failed]
        causes = ["REFUND_FAILED_AT_PAYMENT_PROVIDER"]
        reason = failed[0].get("failure_reason")
        if reason:
            causes.append(re.sub(r"[^A-Z0-9_]", "_", str(reason).upper()))
        return Finding("refund_failed", "action_required", CONFIDENCE_HIGH, causes,
                       [{"party_type": "payment_provider", "party_id": None}], lines,
                       ["REISSUE_REFUND", "NOTIFY_CUSTOMER"], cited, entities)
    # Pending: within SLA unless the complaint arrives after expected_by.
    received_at = _ts(run.case.get("received_at"))
    overdue = [r for r in refunds
               if received_at and _ts(r.get("expected_by")) and received_at > _ts(r["expected_by"])]
    if overdue:
        return Finding("refund_pending", "needs_investigation", 0.5, ["REFUND_PENDING_PAST_SLA"],
                       [{"party_type": "payment_provider", "party_id": None}], [],
                       ["ESCALATE_TO_MANUAL_REVIEW"], cited, entities)
    return Finding("refund_pending", "no_action", CONFIDENCE_HIGH, ["REFUND_WITHIN_SLA"], [], [],
                   ["INFORM_CUSTOMER_REFUND_ETA"], cited, entities)


async def _payment_branch(run: CaseRun, order_ev: dict[str, Any], items_ev: dict[str, Any],
                          order_id: str) -> Finding:
    """duplicate_charge / payment_mismatch / valid_split_payment from captures vs. items."""
    run.assign("payment-agent", "CHECK_PAYMENTS")
    pay_ev = await run.fetch("payment-agent", "get_payments", order_id=order_id)
    payments = [p for p in pay_ev["data"]["payments"] if p.get("status") == "captured"]
    items = items_ev["data"]["items"]
    expected = _money(sum(i["price"] + i["freight_value"] for i in items))
    paid = _money(sum(p["payment_value"] for p in payments))
    groups: dict[tuple[str, float], list[dict[str, Any]]] = {}
    for p in payments:
        groups.setdefault((p["authorization_id"], _money(p["payment_value"])), []).append(p)
    duplicates = [extra for group in groups.values() for extra in group[1:]]
    refs = [p["payment_reference"] for p in payments]
    entities = {"order_ids": [order_id], "payment_references": refs}

    if duplicates:
        run.handoff("payment-agent", "DUPLICATE_CAPTURE", [pay_ev["evidence_ref"]])
        pol = await run.policy("payments")
        lines = [{"reason_code": "DUPLICATE_CAPTURE_REFUND",
                  "amount_brl": _money(p["payment_value"]), "entity_id": p["payment_reference"]}
                 for p in duplicates]
        return Finding("duplicate_charge", "action_required", CONFIDENCE_HIGH,
                       ["DUPLICATE_CAPTURE"],
                       [{"party_type": "payment_provider", "party_id": None}], lines,
                       ["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"],
                       [order_ev["evidence_ref"], pay_ev["evidence_ref"], pol["evidence_ref"]],
                       entities)
    cited_basis = [order_ev["evidence_ref"], items_ev["evidence_ref"], pay_ev["evidence_ref"]]
    entities["item_ids"] = [i["item_id"] for i in items]
    if paid > expected + MONEY_EPS:
        run.handoff("payment-agent", "OVERCHARGE", [pay_ev["evidence_ref"]])
        pol = await run.policy("payments")
        entity = refs[0] if len(refs) == 1 else order_id
        lines = [{"reason_code": "OVERCHARGE_REFUND", "amount_brl": _money(paid - expected),
                  "entity_id": entity}]
        return Finding("payment_mismatch", "action_required", CONFIDENCE_HIGH,
                       ["CAPTURED_ABOVE_ORDER_TOTAL"],
                       [{"party_type": "payment_provider", "party_id": None}], lines,
                       ["REFUND_OVERCHARGE", "NOTIFY_CUSTOMER"],
                       [*cited_basis, pol["evidence_ref"]], entities)
    if len(payments) > 1 and abs(paid - expected) <= MONEY_EPS:
        run.handoff("payment-agent", "VALID_SPLIT_PAYMENT", [pay_ev["evidence_ref"]])
        pol = await run.policy("payments")
        return Finding("valid_split_payment", "no_action", CONFIDENCE_HIGH,
                       ["SPLIT_PAYMENT_MATCHES_ORDER_TOTAL"], [], [],
                       ["EXPLAIN_SPLIT_PAYMENT_TO_CUSTOMER"],
                       [*cited_basis, pol["evidence_ref"]], entities)
    run.handoff("payment-agent", "PAYMENT_MATCHES_ORDER", [pay_ev["evidence_ref"]])
    pol = await run.policy("payments")
    return Finding("unsupported_claim", "no_action", CONFIDENCE_HIGH,
                   ["CLAIM_CONTRADICTED_BY_PAYMENTS"], [], [], ["INFORM_CUSTOMER_NO_ISSUE_FOUND"],
                   [*cited_basis, pol["evidence_ref"]], entities)


def _conflict(field_name: str, order_value: str | None, shipment_value: str | None) -> bool:
    return bool(order_value and shipment_value and _ts(order_value) != _ts(shipment_value))


async def _delivery_branch(run: CaseRun, order_ev: dict[str, Any], items_ev: dict[str, Any],
                           order_id: str) -> Finding:
    """late_delivery_seller / late_delivery_logistics / unsupported_claim from shipment data."""
    order = order_ev["data"]
    items = items_ev["data"]["items"]
    run.assign("shipment-agent", "CHECK_SHIPMENT")
    ship_ev = await run.fetch("shipment-agent", "get_shipment", order_id=order_id)
    ship = ship_ev["data"]
    if not ship.get("found", True) or not ship.get("delivered_at"):
        run.handoff("shipment-agent", "NOT_DELIVERED", [ship_ev["evidence_ref"]])
        return Finding("insufficient_evidence", "needs_investigation", CONFIDENCE_NOT_FOUND,
                       ["NO_DELIVERY_RECORD"], [{"party_type": "unknown", "party_id": None}], [],
                       ["ESCALATE_TO_MANUAL_REVIEW"],
                       [order_ev["evidence_ref"], ship_ev["evidence_ref"]],
                       {"order_ids": [order_id]})

    # Source conflicts between the order record and carrier tracking.
    pairs = [
        ("delivery_date", order.get("order_delivered_customer_date"), ship.get("delivered_at")),
        ("handed_to_carrier_at", order.get("order_delivered_carrier_date"),
         ship.get("handed_to_carrier_at")),
        ("estimated_delivery_date", order.get("order_estimated_delivery_date"),
         ship.get("estimated_delivery_date")),
    ]
    conflicting = [name for name, a, b in pairs if _conflict(name, a, b)]
    conflicts: list[dict[str, Any]] = []
    extra_refs: list[str] = []
    selected = "shipment"
    if conflicting:
        src_ev = await run.policy("data_sources")
        extra_refs.append(src_ev["evidence_ref"])
        rule = str(src_ev["data"].get("delivery_date", "")).lower()
        selected = "shipment" if ("carrier" in rule or "shipment" in rule) else None
        conflicts = [{"field": name, "sources": ["order", "shipment"],
                      "selected_source": selected,
                      "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE" if selected
                      else "UNRESOLVED_SOURCE_CONFLICT"} for name in conflicting]
        if selected is None:
            run.handoff("shipment-agent", "SOURCE_CONFLICT_UNRESOLVED", [ship_ev["evidence_ref"]])
            return Finding("insufficient_evidence", "needs_investigation", CONFIDENCE_DEGRADED,
                           ["UNRESOLVED_SOURCE_CONFLICT"],
                           [{"party_type": "unknown", "party_id": None}], [],
                           ["ESCALATE_TO_MANUAL_REVIEW"],
                           [order_ev["evidence_ref"], ship_ev["evidence_ref"], *extra_refs],
                           {"order_ids": [order_id]}, conflicts)

    delivered = _ts(ship["delivered_at"])  # carrier tracking is authoritative
    estimated = _ts(ship.get("estimated_delivery_date") or order["order_estimated_delivery_date"])
    late = delivered.date() > estimated.date()  # calendar days, not hours
    entities = {"order_ids": [order_id], "shipment_ids": [ship["shipment_id"]]}
    policy_ev = await run.policy("late_delivery")
    cited = [order_ev["evidence_ref"], ship_ev["evidence_ref"], policy_ev["evidence_ref"],
             *extra_refs]
    confidence = CONFIDENCE_CONFLICT if conflicts else CONFIDENCE_HIGH
    if not late:
        run.handoff("shipment-agent", "DELIVERED_ON_TIME", [ship_ev["evidence_ref"]])
        return Finding("unsupported_claim", "no_action", confidence,
                       ["DELIVERED_BY_ESTIMATED_DATE"], [], [],
                       ["INFORM_CUSTOMER_NO_ISSUE_FOUND"], cited, entities, conflicts)

    limits = [_ts(i["shipping_limit_date"]) for i in items if i.get("shipping_limit_date")]
    latest_limit = max(limits) if limits else _ts(ship.get("shipping_limit_date"))
    handed = _ts(ship["handed_to_carrier_at"])
    seller_late = handed is not None and latest_limit is not None and handed > latest_limit
    freight = _money(sum(i["freight_value"] for i in items))
    cited.insert(1, items_ev["evidence_ref"])
    entities["item_ids"] = [i["item_id"] for i in items]
    entities["seller_ids"] = sorted({i["seller_id"] for i in items})
    lines = [{"reason_code": "LATE_DELIVERY_FREIGHT_REFUND", "amount_brl": freight,
              "entity_id": order_id}]
    if seller_late:
        run.handoff("shipment-agent", "LATE_SELLER_HANDOFF", [ship_ev["evidence_ref"]])
        parties = [{"party_type": "seller", "party_id": s} for s in entities["seller_ids"]]
        return Finding("late_delivery_seller", "action_required", confidence,
                       ["SELLER_HANDED_TO_CARRIER_AFTER_LIMIT", "LATE_DELIVERY"], parties, lines,
                       ["REFUND_FREIGHT", "NOTIFY_SELLER_LATE_HANDOFF", "NOTIFY_CUSTOMER"],
                       cited, entities, conflicts)
    run.handoff("shipment-agent", "LATE_CARRIER_TRANSIT", [ship_ev["evidence_ref"]])
    return Finding("late_delivery_logistics", "action_required", confidence,
                   ["CARRIER_TRANSIT_DELAY", "LATE_DELIVERY"],
                   [{"party_type": "logistics_provider", "party_id": ship.get("carrier_id")}],
                   lines, ["REFUND_FREIGHT", "OPEN_CARRIER_CLAIM", "NOTIFY_CUSTOMER"],
                   cited, entities, conflicts)


async def _not_fulfilled_branch(run: CaseRun, order_ev: dict[str, Any], items_ev: dict[str, Any],
                                order_id: str) -> Finding:
    """canceled / unavailable orders: refund state first, then the captured amount."""
    status = order_ev["data"]["order_status"]
    run.assign("refund-agent", "CHECK_REFUNDS")
    refunds_ev = await run.fetch("refund-agent", "get_refunds", order_id=order_id)
    if refunds_ev["data"]["refunds"]:
        run.handoff("refund-agent", "REFUND_EXISTS", [refunds_ev["evidence_ref"]])
        return await _refund_branch(run, order_ev, refunds_ev, order_id)
    run.handoff("refund-agent", "NO_REFUND_ISSUED", [refunds_ev["evidence_ref"]])

    run.assign("payment-agent", "CHECK_CAPTURES")
    pay_ev = await run.fetch("payment-agent", "get_payments", order_id=order_id)
    payments = [p for p in pay_ev["data"]["payments"] if p.get("status") == "captured"]
    captured = _money(sum(p["payment_value"] for p in payments))
    run.handoff("payment-agent", "CAPTURED" if captured > 0 else "NOTHING_CAPTURED",
                [pay_ev["evidence_ref"]])
    refund_ev = await run.policy("refund")
    items = items_ev["data"]["items"]
    entities = {"order_ids": [order_id],
                "payment_references": [p["payment_reference"] for p in payments]}
    cited = [order_ev["evidence_ref"], pay_ev["evidence_ref"], refund_ev["evidence_ref"]]
    if captured <= 0:
        return Finding("unsupported_claim", "no_action", CONFIDENCE_HIGH,
                       ["NO_CAPTURE_FOR_ORDER"], [], [], ["INFORM_CUSTOMER_NO_ISSUE_FOUND"],
                       cited, entities)
    entity_key = str(refund_ev["data"].get("refund_line_entity", "order_id"))
    entity_id = order_id if entity_key == "order_id" else entities["payment_references"][0]
    if status == "unavailable":
        cited.insert(1, items_ev["evidence_ref"])  # items: [] is evidence of the stock-out
        entities["item_ids"] = [i["item_id"] for i in items]
        entities["seller_ids"] = sorted({i["seller_id"] for i in items})
        parties = ([{"party_type": "seller", "party_id": s} for s in entities["seller_ids"]]
                   or [{"party_type": "platform", "party_id": None}])
        return Finding("unavailable_order_paid", "action_required", CONFIDENCE_HIGH,
                       ["ITEM_UNAVAILABLE_AFTER_PAYMENT"], parties,
                       [{"reason_code": "UNAVAILABLE_ORDER_FULL_REFUND", "amount_brl": captured,
                         "entity_id": entity_id}],
                       ["REFUND_FULL_CAPTURED_AMOUNT", "NOTIFY_CUSTOMER"], cited, entities)
    return Finding("canceled_order_paid", "action_required", CONFIDENCE_HIGH,
                   ["ORDER_CANCELED_AFTER_PAYMENT"],
                   [{"party_type": "platform", "party_id": None}],
                   [{"reason_code": "CANCELED_ORDER_FULL_REFUND", "amount_brl": captured,
                     "entity_id": entity_id}],
                   ["REFUND_FULL_CAPTURED_AMOUNT", "NOTIFY_CUSTOMER"], cited, entities)


# --- verifier -----------------------------------------------------------------------------------
def _verify(run: CaseRun, finding: Finding) -> tuple[Finding, str]:
    """Cross-check before finalizing; downgrade (never 'repair') when an invariant fails."""
    problems: list[str] = []
    total = _money(sum(line["amount_brl"] for line in finding.refund_lines))
    if any(ref not in run.received for ref in finding.cited):
        problems.append("UNKNOWN_REF")
    if not finding.cited and finding.primary_issue != "insufficient_evidence":
        problems.append("NO_EVIDENCE")
    if finding.case_status == "no_action" and total > 0:
        problems.append("REFUND_ON_NO_ACTION")
    if finding.case_status == "action_required" and not finding.actions:
        problems.append("ACTION_MISSING")
    if finding.primary_issue == "insufficient_evidence" and (total > 0 or finding.confidence > 0.5):
        problems.append("INSUFFICIENT_NOT_LOW")
    if any(line["amount_brl"] < 0 for line in finding.refund_lines):
        problems.append("NEGATIVE_REFUND")
    if not 0 <= finding.confidence <= 1:
        problems.append("CONFIDENCE_RANGE")
    referenced = set(run.case.get("referenced_order_ids") or [])
    if not set(finding.entities.get("order_ids", [])) <= referenced:
        problems.append("ENTITY_OUT_OF_SCOPE")
    if not problems:
        return finding, "PASS"
    downgraded = Finding("insufficient_evidence", "needs_investigation", CONFIDENCE_DEGRADED,
                         ["VERIFIER_" + problems[0]], [{"party_type": "unknown", "party_id": None}],
                         [], ["ESCALATE_TO_MANUAL_REVIEW"],
                         [r for r in finding.cited if r in run.received], {})
    return downgraded, "DOWNGRADED_" + "_".join(problems)[:60]


def _output(cid: str, f: Finding) -> dict[str, Any]:
    total = _money(sum(line["amount_brl"] for line in f.refund_lines))
    keys = ("order_ids", "item_ids", "seller_ids", "payment_references", "shipment_ids")
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": cid,
        "assessment": {"primary_issue": f.primary_issue, "case_status": f.case_status,
                       "confidence": f.confidence},
        "affected_entities": {k: list(dict.fromkeys(f.entities.get(k, [])))[:20] for k in keys},
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": c, "rank": i + 1} for i, c in enumerate(f.causes[:5])],
            "responsible_parties": f.parties[:5],
        },
        "evidence_refs": list(dict.fromkeys(f.cited))[:30],
        "data_conflicts": f.conflicts[:5],
        "financial_resolution": {"currency": "BRL", "recommended_refund_brl": total,
                                 "refund_lines": f.refund_lines[:10]},
        "resolution_actions": list(dict.fromkeys(f.actions))[:8],
    }


# --- coordinator --------------------------------------------------------------------------------
async def _investigate(run: CaseRun) -> Finding:
    order_ids = run.case.get("referenced_order_ids") or []
    if not order_ids:
        return Finding("insufficient_evidence", "needs_investigation", CONFIDENCE_DEGRADED,
                       ["NO_ORDER_REFERENCED"], [{"party_type": "unknown", "party_id": None}], [],
                       ["ASK_CUSTOMER_FOR_ORDER_ID", "ESCALATE_TO_MANUAL_REVIEW"], [], {})
    order_id = order_ids[0]

    run.assign("order-agent", "LOOKUP_ORDER")
    order_ev = await run.fetch("order-agent", "get_order", order_id=order_id)
    if not order_ev["data"].get("found", True):
        run.handoff("order-agent", "ORDER_NOT_FOUND", [order_ev["evidence_ref"]])
        return Finding("insufficient_evidence", "needs_investigation", CONFIDENCE_NOT_FOUND,
                       ["ORDER_NOT_FOUND"], [{"party_type": "unknown", "party_id": None}], [],
                       ["ESCALATE_TO_MANUAL_REVIEW"], [order_ev["evidence_ref"]], {})
    items_ev = await run.fetch("order-agent", "get_order_items", order_id=order_id)
    run.handoff("order-agent", "ORDER_FOUND",
                [order_ev["evidence_ref"], items_ev["evidence_ref"]])

    status = order_ev["data"].get("order_status")
    if status in ("canceled", "unavailable"):
        return await _not_fulfilled_branch(run, order_ev, items_ev, order_id)
    intent = _intent(run.case.get("customer_message", ""))
    if intent == "delivery":
        return await _delivery_branch(run, order_ev, items_ev, order_id)
    if intent == "payment":
        return await _payment_branch(run, order_ev, items_ev, order_id)
    # Unclear complaint: check payments first, fall back to delivery if payments are fine.
    finding = await _payment_branch(run, order_ev, items_ev, order_id)
    if finding.primary_issue in ("unsupported_claim", "valid_split_payment"):
        return await _delivery_branch(run, order_ev, items_ev, order_id)
    return finding


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Coordinator: route to specialists, assemble the finding, verify, return the output."""
    run = CaseRun(case, gateway, trace)
    try:
        finding = await _investigate(run)
    except SourceUnavailable as exc:
        # Degrade instead of guessing; keep only evidence really received in this case.
        finding = Finding("insufficient_evidence", "needs_investigation", CONFIDENCE_DEGRADED,
                          [f"SOURCE_UNAVAILABLE_{exc.tool.upper()}"],
                          [{"party_type": "unknown", "party_id": None}], [],
                          ["RETRY_LATER", "ESCALATE_TO_MANUAL_REVIEW"], sorted(run.received), {})
    applied = [r for r in run.policy_refs if r in finding.cited]
    if applied:
        trace.emit(case_id=run.cid, event_type="policy_decided", actor="policy-agent",
                   decision_code=f"RULE_{finding.primary_issue.upper()}", evidence_refs=applied)
    trace.emit(case_id=run.cid, event_type="handoff", actor="coordinator", target="verifier",
               decision_code=f"DRAFT_{finding.primary_issue.upper()}")
    finding, verdict = _verify(run, finding)
    trace.emit(case_id=run.cid, event_type="verification_completed", actor="verifier",
               decision_code=verdict, evidence_refs=list(dict.fromkeys(finding.cited)) or None,
               attributes={"primary_issue": finding.primary_issue,
                           "confidence": finding.confidence})
    return _output(run.cid, finding)
