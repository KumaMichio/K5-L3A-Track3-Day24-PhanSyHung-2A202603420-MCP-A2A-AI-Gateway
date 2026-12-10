"""In-process tests for the case-review MCP Apps server (``from mcp import Client``)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from case_review import UI_URI, build_server
from mcp import Client
from mcp.server.apps import APP_MIME_TYPE

CID = "L3A_TEST_001"
LINKED = "ev_MOCK_" + "a" * 24
ORPHAN = "ev_MOCK_" + "b" * 24  # cited in the output, never consumed in the trace


def _event(event_type: str, actor: str, **extra) -> dict:
    return {"schema_version": "day24-trace-event-v1", "event_id": "evt_" + "x" * 16,
            "case_id": CID, "event_type": event_type, "actor": actor,
            "occurred_at": "2026-12-10T04:00:00Z", **extra}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "outputs").mkdir()
    (tmp_path / "traces").mkdir()
    output = {
        "schema_version": "day24-l3a-output-v2", "case_id": CID,
        "assessment": {"primary_issue": "canceled_order_paid", "case_status": "action_required",
                       "confidence": 0.92},
        "affected_entities": {"order_ids": ["o1"], "item_ids": [], "seller_ids": [],
                              "payment_references": [], "shipment_ids": []},
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": "ORDER_CANCELED_AFTER_PAYMENT", "rank": 1}],
            "responsible_parties": [{"party_type": "platform", "party_id": None}]},
        "evidence_refs": [LINKED, ORPHAN],
        "data_conflicts": [],
        "financial_resolution": {"currency": "BRL", "recommended_refund_brl": 56.47,
                                 "refund_lines": [{"reason_code": "CANCELED_ORDER_FULL_REFUND",
                                                   "amount_brl": 56.47, "entity_id": "o1"}]},
        "resolution_actions": ["REFUND_FULL_CAPTURED_AMOUNT"],
    }
    (tmp_path / "outputs" / f"{CID}.json").write_text(json.dumps(output), encoding="utf-8")
    events = [
        _event("case_received", "coordinator"),
        _event("task_assigned", "coordinator", target="order-agent", decision_code="LOOKUP_ORDER"),
        _event("tool_result_consumed", "order-agent", tool_name="get_order",
               evidence_refs=[LINKED]),
        _event("handoff", "order-agent", target="coordinator", decision_code="ORDER_FOUND"),
        _event("verification_completed", "verifier", decision_code="PASS"),
        _event("case_finalized", "coordinator"),
        {**_event("case_received", "coordinator"), "case_id": "OTHER_CASE"},  # other case
    ]
    (tmp_path / "traces" / "trace.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    (tmp_path / "secrets.json").write_text('{"MCP_API_KEY": "sk-team-never-leak"}')
    return tmp_path


def run(coro):
    return asyncio.run(coro)


def test_tools_carry_ui_meta(root: Path) -> None:
    async def go():
        async with Client(build_server(root)) as client:
            return {t.name: t for t in (await client.list_tools()).tools}

    tools = run(go())
    assert {"review_case", "flag_case", "list_cases", "list_flagged"} <= set(tools)
    assert tools["review_case"].meta["ui"]["resourceUri"] == UI_URI
    assert tools["flag_case"].meta["ui"]["visibility"] == ["app"]
    assert tools["flag_case"].meta["ui"]["resourceUri"] == UI_URI
    assert not (tools["list_cases"].meta or {}).get("ui")


def test_ui_resource_is_self_contained_html(root: Path) -> None:
    async def go():
        async with Client(build_server(root)) as client:
            return await client.read_resource(UI_URI)

    content = run(go()).contents[0]
    assert content.mime_type == APP_MIME_TYPE
    html = content.text
    assert html.lstrip().startswith("<!DOCTYPE html>")
    assert "<script src" not in html and "http://" not in html  # no CDN / remote script
    assert "innerHTML" not in html and "event.source !== window.parent" in html
    for method in ("ui/initialize", "ui/notifications/initialized", "ui/notifications/tool-result",
                   "tools/call", "ui/notifications/size-changed"):
        assert method in html


def test_review_case_links_evidence_and_detects_orphans(root: Path) -> None:
    async def go():
        async with Client(build_server(root)) as client:
            return await client.call_tool("review_case", {"case_id": CID})

    result = run(go())
    assert not result.is_error
    data = result.structured_content
    assert data["assessment"]["primary_issue"] == "canceled_order_paid"
    assert data["recommended_refund_brl"] == 56.47
    assert [e["event_type"] for e in data["timeline"]][0] == "case_received"
    assert len(data["timeline"]) == 6  # the OTHER_CASE event is excluded
    by_ref = {e["evidence_ref"]: e for e in data["evidence"]}
    assert by_ref[LINKED]["consumed_by"] == ["order-agent (get_order)"]
    assert by_ref[ORPHAN]["linked"] is False and by_ref[ORPHAN]["label"] == "không liên kết"
    assert data["unlinked_refs"] == [ORPHAN]
    text = result.content[0].text  # meaningful text for hosts without MCP Apps
    assert "canceled_order_paid" in text and "unlinked: 1" in text


@pytest.mark.parametrize("bad", ["../secrets", "..\\secrets", "L3A/../../x", "", "a"])
def test_path_traversal_case_ids_are_rejected(root: Path, bad: str) -> None:
    async def go():
        async with Client(build_server(root)) as client:
            return [await client.call_tool("review_case", {"case_id": bad}),
                    await client.call_tool("flag_case", {"case_id": bad,
                                                         "reason_code": "NEEDS_REVIEW"})]

    for result in run(go()):
        assert result.is_error
        assert "invalid case_id" in result.content[0].text
        assert "sk-team" not in result.content[0].text
    assert not (root / "review" / "flags.jsonl").exists()


def test_flag_case_is_idempotent_and_never_touches_outputs(root: Path) -> None:
    before = (root / "outputs" / f"{CID}.json").read_bytes()

    async def go():
        async with Client(build_server(root)) as client:
            first = await client.call_tool("flag_case", {"case_id": CID,
                                                         "reason_code": "WRONG_REFUND_AMOUNT"})
            second = await client.call_tool("flag_case", {"case_id": CID,
                                                          "reason_code": "WRONG_REFUND_AMOUNT"})
            bad = await client.call_tool("flag_case", {"case_id": CID, "reason_code": "lower"})
            flagged = await client.call_tool("list_flagged", {})
            review = await client.call_tool("review_case", {"case_id": CID})
            return first, second, bad, flagged, review

    first, second, bad, flagged, review = run(go())
    assert first.structured_content["created"] is True
    assert second.structured_content["created"] is False
    assert bad.is_error and "invalid reason_code" in bad.content[0].text
    lines = (root / "review" / "flags.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["reason_code"] == "WRONG_REFUND_AMOUNT"
    assert flagged.structured_content["result"][0]["case_id"] == CID
    assert review.structured_content["flags"][0]["reason_code"] == "WRONG_REFUND_AMOUNT"
    assert (root / "outputs" / f"{CID}.json").read_bytes() == before


def test_concurrent_duplicate_flags_write_one_line(root: Path) -> None:
    async def go():
        async with Client(build_server(root)) as client:
            await asyncio.gather(*[client.call_tool(
                "flag_case", {"case_id": CID, "reason_code": "NEEDS_HUMAN_APPROVAL"})
                for _ in range(5)])

    run(go())
    assert len((root / "review" / "flags.jsonl").read_text().splitlines()) == 1


def test_list_cases_for_the_model(root: Path) -> None:
    async def go():
        async with Client(build_server(root)) as client:
            return await client.call_tool("list_cases", {})

    rows = run(go()).structured_content["result"]
    assert rows == [{"case_id": CID, "primary_issue": "canceled_order_paid", "confidence": 0.92,
                     "refund_brl": 56.47}]
