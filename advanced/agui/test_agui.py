"""Tests for the AG-UI bonus: event ordering, state reconstruction, chat, solver errors.

The evidence source is a scripted fake (no network, no mock-data files); ``solve_case`` is the
real workflow from ``src/student_agent/workflow.py``.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from ag_ui.core import RunAgentInput, UserMessage
from ag_ui.encoder import EventEncoder
from agui_server import AguiAgent, rule_answer

from student_agent.llm_gateway import LLMGateway
from student_agent.resilience import ResilientGateway, RetryPolicy
from student_agent.workflow import solve_case

REPO = Path(__file__).resolve().parents[2]
CID = "L3A_MOCK_001"
OID = "82b564e3b8efa4e060e5c950cb6fa9ad"
REQUIRED_WORKFLOW_EVENTS = {"case_received", "task_assigned", "handoff",
                            "verification_completed", "case_finalized"}

DATA = {  # a canceled order that was still charged
    "get_order": ("order", {"order_id": OID, "customer_id": "c1", "order_status": "canceled",
                            "order_estimated_delivery_date": "2018-08-10 00:00:00"}),
    "get_order_items": ("item", {"order_id": OID, "found": True, "items": [
        {"item_id": f"{OID}#1", "order_item_id": 1, "product_id": "p1", "seller_id": "s1",
         "shipping_limit_date": "2018-07-25 10:45:15", "price": 40.0, "freight_value": 16.47}]}),
    "get_refunds": ("refund", {"order_id": OID, "found": True, "refunds": []}),
    "get_payments": ("payment", {"order_id": OID, "found": True, "payments": [
        {"payment_reference": "pay_1", "authorization_id": "auth_1", "payment_value": 56.47,
         "status": "captured"}]}),
    "get_policy": ("policy", {"topic": "refund", "refund_line_entity": "order_id",
                              "canceled_or_unavailable_after_payment": "Refund the full amount"}),
}


class FakeSource:
    """Scripted evidence source; ``fail_first`` tools raise one transient 503 first."""

    def __init__(self, fail_first: tuple[str, ...] = ()) -> None:
        self._fail = set(fail_first)
        self._seq = itertools.count(1)
        self.calls: list[str] = []

    async def list_tools(self) -> list[str]:
        return sorted(DATA)

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        self.calls.append(tool_name)
        if tool_name in self._fail:
            self._fail.discard(tool_name)
            raise RuntimeError("MCP tool failed: 503 service unavailable, try again")
        domain, data = DATA[tool_name]
        return {"schema_version": "day24-mcp-evidence-v1",
                "evidence_ref": f"ev_TEST_{next(self._seq):024d}",
                "result_hash": "sha256:" + "0" * 64, "domain": domain,
                "data": copy.deepcopy(data)}


def factory(source: FakeSource):
    @asynccontextmanager
    async def make():
        async def no_sleep(_: float) -> None:
            return None

        yield ResilientGateway(source, RetryPolicy(base_delay=0), sleep=no_sleep)

    return make


@pytest.fixture
def agent_root(tmp_path: Path) -> Path:
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs" / f"{CID}.json").write_text(json.dumps({
        "case_id": CID, "channel": "email", "received_at": "2018-07-21T10:32:58Z",
        "customer_id": "c1", "referenced_order_ids": [OID],
        "customer_message": f"My order {OID} was canceled but I was still charged."}))
    shutil.copytree(REPO / "contracts", tmp_path / "contracts")  # schemas for trace/output
    return tmp_path


def make_agent(root: Path, source: FakeSource | None = None, solver=solve_case) -> AguiAgent:
    return AguiAgent(root, solver=solver, gateway_factory=factory(source or FakeSource()),
                     llm=LLMGateway([]))  # no provider: rule fallback only


def run_input(thread: str, *, case_id: str | None = None, text: str = "") -> RunAgentInput:
    messages = [UserMessage(id="u1", role="user", content=text)] if text else []
    return RunAgentInput(thread_id=thread, run_id=f"run-{thread}-{text[:5]}", messages=messages,
                         state={}, tools=[], context=[],
                         forwarded_props={"case_id": case_id} if case_id else {})


def collect(agent: AguiAgent, run: RunAgentInput) -> list[dict[str, Any]]:
    """Run the agent and decode the SSE wire format back to dicts."""
    encoder = EventEncoder()

    async def go() -> list[str]:
        return [encoder.encode(event) async for event in agent.run(run)]

    frames = asyncio.run(go())
    for frame in frames:
        assert frame.startswith("data: ") and frame.endswith("\n\n")
    return [json.loads(frame[len("data: "):]) for frame in frames]


def check_ordering(events: list[dict[str, Any]]) -> None:
    """The ordering rules of docs/advanced/02-ag-ui.md."""
    types = [e["type"] for e in events]
    assert types[0] == "RUN_STARTED"
    assert types[-1] in ("RUN_FINISHED", "RUN_ERROR")
    assert types.count("RUN_FINISHED") + types.count("RUN_ERROR") == 1
    messages: dict[str, list[str]] = {}
    tools: dict[str, list[str]] = {}
    steps: list[str] = []
    for e in events:
        t = e["type"]
        if t.startswith("TEXT_MESSAGE_"):
            messages.setdefault(e["messageId"], []).append(t)
        elif t.startswith("TOOL_CALL_"):
            tools.setdefault(e["toolCallId"], []).append(t)
        elif t == "STEP_STARTED":
            steps.append(e["stepName"])
        elif t == "STEP_FINISHED":
            assert e["stepName"] in steps, f"STEP_FINISHED without start: {e['stepName']}"
            steps.remove(e["stepName"])
    assert not steps, f"steps never finished: {steps}"
    for seq in messages.values():
        assert seq[0] == "TEXT_MESSAGE_START" and seq[-1] == "TEXT_MESSAGE_END"
        assert set(seq[1:-1]) == {"TEXT_MESSAGE_CONTENT"}
    for seq in tools.values():
        assert seq == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"]


def apply_patch(doc: Any, ops: list[dict[str, Any]]) -> Any:
    """Minimal RFC 6902 add/replace/remove, as the frontend does it."""
    for op in ops:
        *parents, last = [p.replace("~1", "/").replace("~0", "~")
                          for p in op["path"].lstrip("/").split("/")]
        target = doc
        for key in parents:
            target = target[int(key)] if isinstance(target, list) else target[key]
        if op["op"] == "add" and isinstance(target, list):
            target.append(op["value"]) if last == "-" else target.insert(int(last), op["value"])
        elif op["op"] in ("add", "replace"):
            if isinstance(target, list):
                target[int(last)] = op["value"]
            else:
                target[last] = op["value"]
        elif op["op"] == "remove":
            del target[int(last) if isinstance(target, list) else last]
    return doc


def test_investigation_stream_follows_ordering_rules(agent_root: Path) -> None:
    source = FakeSource(fail_first=("get_payments",))
    events = collect(make_agent(agent_root, source), run_input("t1", case_id=CID))
    check_ordering(events)
    assert events[-1]["type"] == "RUN_FINISHED"
    names = [e["toolCallName"] for e in events if e["type"] == "TOOL_CALL_START"]
    assert names == ["get_order", "get_order_items", "get_refunds", "get_payments", "get_policy"]
    results = {e["toolCallId"]: json.loads(e["content"]) for e in events
               if e["type"] == "TOOL_CALL_RESULT"}
    for summary in results.values():  # summaries only: no customer data on the wire
        assert set(summary) == {"evidence_ref", "domain", "found", "attempts"}
    assert sorted(s["attempts"] for s in results.values()) == [1, 1, 1, 1, 2]  # one retry
    assert source.calls.count("get_payments") == 2
    steps = [e["stepName"] for e in events if e["type"] == "STEP_STARTED"]
    expected_steps = {"order-agent", "refund-agent", "payment-agent", "policy-agent", "verifier"}
    assert expected_steps <= set(steps)
    assert '"price"' not in json.dumps([e for e in events if e["type"].startswith("TOOL_CALL")])


def test_snapshot_plus_deltas_rebuild_final_state(agent_root: Path) -> None:
    events = collect(make_agent(agent_root), run_input("t2", case_id=CID))
    snapshots = [e for e in events if e["type"] == "STATE_SNAPSHOT"]
    assert len(snapshots) == 1
    state = copy.deepcopy(snapshots[0]["snapshot"])
    assert state["status"] == "running"
    for e in events:
        if e["type"] == "STATE_DELTA":
            state = apply_patch(state, e["delta"])
    assert state["status"] == "done"
    assert state["output"]["case_id"] == CID
    assert state["output"]["assessment"]["primary_issue"] == "canceled_order_paid"
    assert state["output"]["financial_resolution"]["recommended_refund_brl"] == 56.47
    assert {t["event_type"] for t in state["timeline"]} >= REQUIRED_WORKFLOW_EVENTS
    assert len(state["tool_calls"]) == 5 and state["stats"]["requests"] == 5
    trace = (agent_root / "traces" / "agui-trace.jsonl").read_text().splitlines()
    assert len(trace) == len(state["timeline"])  # demo trace written to its own file
    assert not (agent_root / "traces" / "trace.jsonl").exists()


def test_follow_up_question_is_answered_from_the_output(agent_root: Path) -> None:
    agent = make_agent(agent_root)
    collect(agent, run_input("t3", case_id=CID))
    for question, expected in [("Hoàn bao nhiêu?", "56.47"),
                               ("Ai chịu trách nhiệm?", "platform"),
                               ("Bằng chứng nào?", "ev_TEST_")]:
        events = collect(agent, run_input("t3", text=question))
        check_ordering(events)
        text = "".join(e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")
        assert expected in text, (question, text)
        assert not any(e["type"].startswith("TOOL_CALL") for e in events)  # no new MCP calls
    other = collect(agent, run_input("other-thread", text="Hoàn bao nhiêu?"))
    other_text = "".join(e["delta"] for e in other if e["type"] == "TEXT_MESSAGE_CONTENT")
    assert "Chưa có case" in other_text  # threads do not share outputs


@pytest.mark.parametrize("error", [NotImplementedError("Implement solve_case"),
                                   RuntimeError("boom")])
def test_solver_error_ends_with_run_error(agent_root: Path, error: Exception) -> None:
    async def broken(case, gateway, trace):
        await gateway.try_call("get_order", case_id=case["case_id"],
                               order_id=case["referenced_order_ids"][0])
        trace.emit(case_id=case["case_id"], event_type="task_assigned", actor="coordinator",
                   target="order-agent", decision_code="LOOKUP_ORDER")
        raise error

    events = collect(make_agent(agent_root, solver=broken), run_input("t4", case_id=CID))
    check_ordering(events)
    assert events[-1]["type"] == "RUN_ERROR"
    assert type(error).__name__ in events[-1]["message"]
    assert "RUN_FINISHED" not in [e["type"] for e in events]


def test_unknown_case_is_a_clean_run_error(agent_root: Path) -> None:
    events = collect(make_agent(agent_root), run_input("t5", case_id="L3A_MOCK_999"))
    check_ordering(events)
    assert events[-1]["type"] == "RUN_ERROR" and "unknown case" in events[-1]["message"]


def test_rule_answer_without_output() -> None:
    assert "Chưa có case" in rule_answer("hoàn bao nhiêu", None)
