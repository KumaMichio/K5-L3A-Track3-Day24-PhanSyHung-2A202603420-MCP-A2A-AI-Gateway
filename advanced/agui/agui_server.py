"""AG-UI bonus: stream a live ``solve_case`` investigation to a browser, then chat about it.

``solve_case`` is not modified. It runs with two observers:
- ``ObservingGateway`` wraps ``ResilientGateway``: every MCP call becomes
  TOOL_CALL_START -> TOOL_CALL_ARGS -> TOOL_CALL_END -> TOOL_CALL_RESULT, where the result is only a
  summary ``{evidence_ref, domain, found, attempts}``, never the customer data;
- ``ObservingTrace`` writes the trace (to ``traces/agui-trace.jsonl``, not the graded trace) and
  turns ``task_assigned`` / ``handoff`` into STEP_STARTED / STEP_FINISHED and every event into a
  STATE_DELTA ``add /timeline/-``.

Run:  day24 mock-server --fault-rate 0.05     (terminal 1)
      python advanced/agui/agui_server.py      (terminal 2, http://127.0.0.1:8003)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

from ag_ui.core import (
    BaseEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from ag_ui.encoder import EventEncoder

from student_agent.cases import CASE_ID_PATTERN
from student_agent.contracts import Contracts
from student_agent.llm_gateway import LLMGateway, build_llm_gateway_from_env
from student_agent.resilience import GatewayError, ResilientGateway, ToolOutcome
from student_agent.trace import TraceWriter

Solver = Callable[[dict[str, Any], Any, Any], Awaitable[dict[str, Any]]]
GatewayFactory = Callable[[], AbstractAsyncContextManager[ResilientGateway]]
Emit = Callable[[BaseEvent], None]

CASE_IN_TEXT = re.compile(r"\b([A-Z][A-Z0-9]*_[A-Z0-9_]*\d)\b")
INDEX_HTML = Path(__file__).with_name("index.html")
_DONE = object()


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


# --- observers -------------------------------------------------------------------------------
class ObservingGateway:
    """Same ``call`` / ``try_call`` / ``list_tools`` interface as ``ResilientGateway``."""

    def __init__(self, inner: ResilientGateway, emit: Emit) -> None:
        self._inner = inner
        self._emit = emit

    @property
    def stats(self):  # noqa: ANN201 - mirrors ResilientGateway.stats
        return self._inner.stats

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    def _start(self, tool_name: str, case_id: str, arguments: dict[str, str]) -> tuple[str, int]:
        call_id = _id("tc")
        self._emit(ToolCallStartEvent(tool_call_id=call_id, tool_call_name=tool_name))
        self._emit(ToolCallArgsEvent(tool_call_id=call_id,
                                     delta=json.dumps({"case_id": case_id, **arguments})))
        self._emit(ToolCallEndEvent(tool_call_id=call_id))
        return call_id, self._inner.stats.retries

    def _finish(self, call_id: str, tool_name: str, retries_before: int,
                evidence: dict[str, Any] | None, error: str | None) -> None:
        attempts = 1 + self._inner.stats.retries - retries_before
        if evidence is not None:
            data = evidence.get("data") or {}
            summary = {"evidence_ref": evidence.get("evidence_ref"),
                       "domain": evidence.get("domain"),
                       "found": bool(data.get("found", True)) if isinstance(data, dict) else True,
                       "attempts": attempts}
        else:
            summary = {"error": error, "attempts": attempts}
        self._emit(ToolCallResultEvent(message_id=_id("msg"), tool_call_id=call_id,
                                       content=json.dumps(summary)))
        self._emit(StateDeltaEvent(delta=[
            {"op": "add", "path": "/tool_calls/-",
             "value": {"id": call_id, "tool": tool_name, "ok": evidence is not None, **summary}},
            {"op": "replace", "path": "/stats", "value": {
                "requests": self._inner.stats.requests,
                "server_calls": self._inner.stats.server_calls,
                "retries": self._inner.stats.retries}},
        ]))

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        call_id, before = self._start(tool_name, case_id, arguments)
        outcome = await self._inner.try_call(tool_name, case_id=case_id, **arguments)
        self._finish(call_id, tool_name, before, outcome.evidence,
                     None if outcome.ok else str(outcome.error_kind))
        return outcome

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        call_id, before = self._start(tool_name, case_id, arguments)
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            self._finish(call_id, tool_name, before, None, str(exc.kind))
            raise
        self._finish(call_id, tool_name, before, evidence, None)
        return evidence


class ObservingTrace:
    """Writes the trace as before, then mirrors it as STEP_* and STATE_DELTA events."""

    def __init__(self, writer: TraceWriter, emit: Emit) -> None:
        self._writer = writer
        self._emit = emit
        self._open: list[str] = []  # step names currently started

    def _step_start(self, name: str) -> None:
        if name in self._open:
            self._step_finish(name)
        self._open.append(name)
        self._emit(StepStartedEvent(step_name=name))

    def _step_finish(self, name: str) -> None:
        if name in self._open:
            self._open.remove(name)
            self._emit(StepFinishedEvent(step_name=name))

    def close_open_steps(self) -> None:
        for name in reversed(list(self._open)):
            self._step_finish(name)

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._writer.emit(**kwargs)
        kind, actor, target = event["event_type"], event["actor"], event.get("target")
        if kind == "task_assigned" and target:
            self._step_start(target)
        elif kind == "handoff" and target == "coordinator":
            self._step_finish(actor)
        elif kind == "handoff" and target == "verifier":
            self._step_start("verifier")
        elif kind == "verification_completed":
            self._step_finish("verifier")
        self._emit(StateDeltaEvent(delta=[{"op": "add", "path": "/timeline/-", "value": {
            key: event.get(key) for key in
            ("occurred_at", "event_type", "actor", "target", "tool_name", "decision_code")}}]))
        return event


# --- chat over the finished output --------------------------------------------------------------
def rule_answer(question: str, output: dict[str, Any] | None) -> str:
    """Deterministic answer built only from the output of the last investigation."""
    if not output:
        return "Chưa có case nào trong cuộc trò chuyện này. Hãy chọn một case_id để điều tra trước."
    q = question.lower()
    a = output["assessment"]
    fin = output["financial_resolution"]
    parties = output["root_cause_analysis"]["responsible_parties"]
    if re.search(r"hoàn|refund|bao nhiêu|how much|tiền|money", q):
        lines = "; ".join(f"{ln['reason_code']} {ln['amount_brl']:.2f} BRL ({ln['entity_id']})"
                          for ln in fin["refund_lines"]) or "không có dòng hoàn tiền"
        return f"Đề xuất hoàn {fin['recommended_refund_brl']:.2f} BRL. Chi tiết: {lines}."
    if re.search(r"\bai\b|chịu|trách nhiệm|responsib|who|lỗi của", q):
        if not parties:
            return "Không có bên nào chịu trách nhiệm: evidence không cho thấy lỗi cần xử lý."
        return "Bên chịu trách nhiệm: " + ", ".join(
            f"{p['party_type']}" + (f" ({p['party_id']})" if p.get("party_id") else "")
            for p in parties) + "."
    if re.search(r"bằng chứng|evidence|\bref|chứng cứ|nguồn", q):
        refs = output["evidence_refs"]
        return f"{len(refs)} evidence_ref được trích dẫn: " + ", ".join(refs) + "."
    if re.search(r"xung đột|conflict|lệch", q):
        conflicts = output["data_conflicts"]
        if not conflicts:
            return "Không có xung đột nguồn dữ liệu trong case này."
        return "; ".join(f"{c['field']}: {' vs '.join(c['sources'])}, chọn {c['selected_source']} "
                         f"({c['resolution_code']})" for c in conflicts) + "."
    causes = ", ".join(c["cause_code"] for c in output["root_cause_analysis"]["ranked_causes"])
    return (f"{output['case_id']}: {a['primary_issue']} / {a['case_status']}, confidence "
            f"{a['confidence']}. Nguyên nhân: {causes}. Hoàn {fin['recommended_refund_brl']:.2f} "
            f"BRL. Hành động: {', '.join(output['resolution_actions'])}.")


async def answer(llm: LLMGateway, question: str, output: dict[str, Any] | None) -> str:
    """LLM (optional) through llm_gateway, always with the rule answer as fallback."""
    if not output:
        return rule_answer(question, output)
    result = await llm.complete(
        system="Answer the question in Vietnamese using ONLY the JSON case output given. "
               "If the output does not contain the answer, say so.",
        prompt=json.dumps({"question": question, "output": output}, ensure_ascii=False),
        fallback=lambda: rule_answer(question, output),
    )
    return result.parsed if isinstance(result.parsed, str) else result.text


def _text_message(text: str) -> list[BaseEvent]:
    mid = _id("msg")
    chunks = [text[i:i + 120] for i in range(0, len(text), 120)] or [""]
    return [TextMessageStartEvent(message_id=mid, role="assistant"),
            *[TextMessageContentEvent(message_id=mid, delta=c) for c in chunks if c],
            TextMessageEndEvent(message_id=mid)]


def _summary(output: dict[str, Any]) -> str:
    a = output["assessment"]
    return (f"Xong {output['case_id']}: {a['primary_issue']} ({a['case_status']}, confidence "
            f"{a['confidence']}), đề xuất hoàn "
            f"{output['financial_resolution']['recommended_refund_brl']:.2f} BRL, "
            f"{len(output['evidence_refs'])} evidence_ref. Hỏi tiếp: hoàn bao nhiêu? ai chịu "
            "trách nhiệm? bằng chứng nào?")


# --- the agent -----------------------------------------------------------------------------------
class AguiAgent:
    def __init__(self, root: Path, *, solver: Solver, gateway_factory: GatewayFactory,
                 trace_path: Path | None = None, llm: LLMGateway | None = None) -> None:
        self.root = root.resolve()
        self.solver = solver
        self.gateway_factory = gateway_factory
        self.trace_path = trace_path or self.root / "traces" / "agui-trace.jsonl"
        self.contracts = Contracts(self.root / "contracts" / "schemas")
        self.llm = llm or build_llm_gateway_from_env()
        self.threads: dict[str, dict[str, Any]] = {}  # threadId -> last output

    def case_ids(self) -> list[str]:
        return sorted(p.stem for p in (self.root / "inputs").glob("*.json")
                      if CASE_ID_PATTERN.fullmatch(p.stem))

    def _load_case(self, case_id: str) -> dict[str, Any]:
        if not CASE_ID_PATTERN.fullmatch(case_id):
            raise ValueError(f"invalid case_id {case_id!r}")
        path = self.root / "inputs" / f"{case_id}.json"
        if not path.is_file():
            raise ValueError(f"unknown case {case_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def _requested_case(run: RunAgentInput) -> tuple[str | None, str]:
        props = run.forwarded_props if isinstance(run.forwarded_props, dict) else {}
        question = ""
        for message in reversed(run.messages):
            if getattr(message, "role", None) == "user":
                content = message.content
                question = content if isinstance(content, str) else ""
                break
        case_id = props.get("case_id")
        if not case_id:
            match = CASE_IN_TEXT.search(question)
            case_id = match.group(1) if match and props.get("action") != "chat" else None
        return case_id, question

    async def run(self, run: RunAgentInput) -> AsyncIterator[BaseEvent]:
        yield RunStartedEvent(thread_id=run.thread_id, run_id=run.run_id)
        case_id, question = self._requested_case(run)
        if case_id is None:
            text = await answer(self.llm, question, self.threads.get(run.thread_id))
            for event in _text_message(text):
                yield event
            yield RunFinishedEvent(thread_id=run.thread_id, run_id=run.run_id)
            return
        async for event in self._investigate(run, case_id):
            yield event

    async def _investigate(self, run: RunAgentInput, case_id: str) -> AsyncIterator[BaseEvent]:
        queue: asyncio.Queue[Any] = asyncio.Queue()
        outcome: dict[str, Any] = {}

        async def work() -> None:
            trace = ObservingTrace(TraceWriter(self.trace_path, self.contracts), queue.put_nowait)
            try:
                case = self._load_case(case_id)
                async with self.gateway_factory() as gateway:
                    observed = ObservingGateway(gateway, queue.put_nowait)
                    trace.emit(case_id=case_id, event_type="case_received", actor="coordinator")
                    try:
                        output = await self.solver(case, observed, trace)
                    finally:
                        gateway.forget_case(case_id)
                    self.contracts.validate_output(output, f"output {case_id}")
                    trace.emit(case_id=case_id, event_type="case_finalized", actor="coordinator")
                outcome["output"] = output
            except Exception as exc:  # NotImplementedError, GatewayError, bad output, ...
                outcome["error"] = f"{type(exc).__name__}: {exc}"[:500]
            finally:
                trace.close_open_steps()
                queue.put_nowait(_DONE)

        yield StateSnapshotEvent(snapshot={
            "status": "running", "case_id": case_id, "timeline": [], "tool_calls": [],
            "stats": {"requests": 0, "server_calls": 0, "retries": 0}, "output": None})
        task = asyncio.create_task(work())
        try:
            while (item := await queue.get()) is not _DONE:
                yield item
            await task
        finally:
            if not task.done():  # client went away mid-stream: stop the investigation
                task.cancel()
        if "error" in outcome:
            yield RunErrorEvent(message=outcome["error"], code="SOLVER_ERROR")
            return
        output = outcome["output"]
        self.threads[run.thread_id] = output
        yield StateDeltaEvent(delta=[{"op": "replace", "path": "/output", "value": output},
                                     {"op": "replace", "path": "/status", "value": "done"}])
        for event in _text_message(_summary(output)):
            yield event
        yield RunFinishedEvent(thread_id=run.thread_id, run_id=run.run_id,
                               result={"case_id": case_id})


# --- HTTP ---------------------------------------------------------------------------------------
def default_gateway_factory(root: Path) -> GatewayFactory:
    from student_agent.config import Settings
    from student_agent.mcp_gateway import connect_gateway

    @asynccontextmanager
    async def factory() -> AsyncIterator[ResilientGateway]:
        settings = Settings.load(root)
        contracts = Contracts(root / "contracts" / "schemas")
        async with connect_gateway(settings.mcp_endpoint, settings.team_api_key, contracts) as raw:
            yield ResilientGateway(raw)

    return factory


def build_app(agent: AguiAgent):  # noqa: ANN201 - Starlette app
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import FileResponse, JSONResponse, StreamingResponse
    from starlette.routing import Route

    encoder = EventEncoder()

    async def index(_: Request) -> FileResponse:
        return FileResponse(INDEX_HTML, media_type="text/html; charset=utf-8")

    async def cases(_: Request) -> JSONResponse:
        return JSONResponse(agent.case_ids())

    async def run_agent(request: Request) -> StreamingResponse:
        run = RunAgentInput.model_validate(await request.json())

        async def stream() -> AsyncIterator[str]:
            async for event in agent.run(run):
                yield encoder.encode(event)

        return StreamingResponse(stream(), media_type=encoder.get_content_type(),
                                 headers={"Cache-Control": "no-cache"})

    return Starlette(routes=[Route("/", index), Route("/cases", cases),
                             Route("/agent", run_agent, methods=["POST"])])


def main() -> None:
    parser = argparse.ArgumentParser(description="AG-UI demo for the Day 24 workflow")
    parser.add_argument("--root", default=".")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8003)
    args = parser.parse_args()
    import uvicorn

    from student_agent.workflow import solve_case

    root = Path(args.root).resolve()
    agent = AguiAgent(root, solver=solve_case, gateway_factory=default_gateway_factory(root))
    print(f"AG-UI demo: http://{args.host}:{args.port}")
    uvicorn.run(build_app(agent), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
