"""MCP Apps bonus: ``case-review`` server, a human review screen for the agent's outputs.

Read-only over ``outputs/`` and ``traces/trace.jsonl``; the only write is ``review/flags.jsonl``.
It never calls the Evidence Gateway and never creates or edits ``ev_...`` refs.

Tools
- ``review_case(case_id)``  model + app, bound to ``ui://case-review/review.html``
- ``flag_case(case_id, reason_code)``  app only (``_meta.ui.visibility = ["app"]``), idempotent
- ``list_cases()`` / ``list_flagged()``  model tools

Run over HTTP:  python advanced/mcp_apps/case_review.py --port 8002   (endpoint /mcp)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from student_agent.cases import CASE_ID_PATTERN

UI_URI = "ui://case-review/review.html"
REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
HTML_PATH = Path(__file__).with_name("review.html")
TIMELINE_FIELDS = ("occurred_at", "actor", "event_type", "target", "tool_name", "decision_code")
UNLINKED = "không liên kết"


def _check_case_id(case_id: str) -> str:
    """Reject anything that is not a plain case id (blocks ``../secrets`` path traversal)."""
    if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
        raise ToolError(f"invalid case_id {case_id!r}: must match {CASE_ID_PATTERN.pattern}")
    return case_id


class ReviewStore:
    """File access for the review server, rooted at the repository."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.outputs = self.root / "outputs"
        self.trace_path = self.root / "traces" / "trace.jsonl"
        self.flags_path = self.root / "review" / "flags.jsonl"
        self._lock = asyncio.Lock()

    def output(self, case_id: str) -> dict[str, Any]:
        path = self.outputs / f"{_check_case_id(case_id)}.json"
        if path.resolve().parent != self.outputs.resolve() or not path.is_file():
            raise ToolError(f"no output for {case_id}: run `day24 run` first")
        return json.loads(path.read_text(encoding="utf-8"))

    def case_ids(self) -> list[str]:
        return sorted(p.stem for p in self.outputs.glob("*.json")
                      if CASE_ID_PATTERN.fullmatch(p.stem))

    def trace(self, case_id: str) -> list[dict[str, Any]]:
        if not self.trace_path.is_file():
            return []
        events = []
        with self.trace_path.open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    event = json.loads(line)
                    if event.get("case_id") == case_id:
                        events.append(event)
        return events

    def flags(self) -> list[dict[str, Any]]:
        if not self.flags_path.is_file():
            return []
        return [json.loads(line) for line in
                self.flags_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    async def add_flag(self, case_id: str, reason_code: str) -> tuple[dict[str, Any], bool]:
        async with self._lock:  # check-then-append must not race
            for flag in self.flags():
                if flag["case_id"] == case_id and flag["reason_code"] == reason_code:
                    return flag, False
            flag = {"case_id": case_id, "reason_code": reason_code,
                    "flagged_at": datetime.now(UTC).isoformat().replace("+00:00", "Z")}
            self.flags_path.parent.mkdir(parents=True, exist_ok=True)
            with self.flags_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(flag, ensure_ascii=False) + "\n")
            return flag, True


def build_review(store: ReviewStore, case_id: str) -> dict[str, Any]:
    """Everything the review screen shows for one case."""
    output = store.output(case_id)
    events = store.trace(case_id)
    consumed_by: dict[str, list[str]] = {}
    for event in events:
        if event.get("event_type") == "tool_result_consumed":
            for ref in event.get("evidence_refs") or []:
                consumed_by.setdefault(ref, []).append(
                    f"{event['actor']} ({event.get('tool_name') or '?'})")
    evidence = [{"evidence_ref": ref, "consumed_by": consumed_by.get(ref, []),
                 "linked": ref in consumed_by, "label": ", ".join(consumed_by[ref])
                 if ref in consumed_by else UNLINKED}
                for ref in output.get("evidence_refs", [])]
    finance = output.get("financial_resolution", {})
    return {
        "case_id": case_id,
        "assessment": output.get("assessment", {}),
        "recommended_refund_brl": finance.get("recommended_refund_brl", 0),
        "refund_lines": finance.get("refund_lines", []),
        "responsible_parties": output.get("root_cause_analysis", {}).get("responsible_parties", []),
        "ranked_causes": output.get("root_cause_analysis", {}).get("ranked_causes", []),
        "data_conflicts": output.get("data_conflicts", []),
        "resolution_actions": output.get("resolution_actions", []),
        "timeline": [{k: e.get(k) for k in TIMELINE_FIELDS} for e in events],
        "evidence": evidence,
        "unlinked_refs": [e["evidence_ref"] for e in evidence if not e["linked"]],
        "flags": [f for f in store.flags() if f["case_id"] == case_id],
    }


def _review_text(review: dict[str, Any]) -> str:
    """Plain-text fallback for hosts that do not render MCP Apps."""
    a = review["assessment"]
    lines = [
        f"{review['case_id']}: {a.get('primary_issue')} / {a.get('case_status')} "
        f"(confidence {a.get('confidence')})",
        f"Refund: {review['recommended_refund_brl']} BRL in {len(review['refund_lines'])} line(s)",
        "Responsible: " + (", ".join(f"{p['party_type']}:{p.get('party_id') or '-'}"
                                     for p in review["responsible_parties"]) or "none"),
        f"Data conflicts: {len(review['data_conflicts'])}",
        f"Trace events: {len(review['timeline'])}",
        f"Evidence refs: {len(review['evidence'])}, unlinked: {len(review['unlinked_refs'])}",
    ]
    if review["flags"]:
        lines.append("Flags: " + ", ".join(f["reason_code"] for f in review["flags"]))
    return "\n".join(lines)


def build_server(root: Path) -> MCPServer:
    store = ReviewStore(root)
    apps = Apps()

    @apps.tool(resource_uri=UI_URI, name="review_case",
               description="Review one case: assessment, refund lines, responsibility, data "
               "conflicts, trace timeline and evidence linkage. Renders a review screen.")
    def review_case(case_id: str) -> CallToolResult:
        review = build_review(store, case_id)
        return CallToolResult(content=[TextContent(type="text", text=_review_text(review))],
                              structured_content=review)

    @apps.tool(resource_uri=UI_URI, visibility=["app"], name="flag_case",
               description="Flag a case for manual follow-up (UI only). Idempotent per "
               "(case_id, reason_code). Writes review/flags.jsonl, never outputs/.")
    async def flag_case(case_id: str, reason_code: str) -> CallToolResult:
        _check_case_id(case_id)
        if not isinstance(reason_code, str) or not REASON_CODE_PATTERN.fullmatch(reason_code):
            raise ToolError(f"invalid reason_code {reason_code!r}: must match "
                            f"{REASON_CODE_PATTERN.pattern}")
        store.output(case_id)  # only existing cases can be flagged
        flag, created = await store.add_flag(case_id, reason_code)
        text = (f"Flagged {case_id} as {reason_code}" if created
                else f"{case_id} already flagged as {reason_code}")
        return CallToolResult(content=[TextContent(type="text", text=text)],
                              structured_content={"flag": flag, "created": created})

    apps.add_html_resource(UI_URI, HTML_PATH.read_text(encoding="utf-8"),
                           name="case-review", title="Case review", prefers_border=True)

    server = MCPServer(
        "case-review",
        instructions="Human review of Day 24 agent outputs. Read-only over outputs/ and traces/.",
        extensions=[apps],
    )

    @server.tool(description="All cases with an output: id, primary issue, confidence, refund.")
    def list_cases() -> list[dict[str, Any]]:
        rows = []
        for case_id in store.case_ids():
            output = store.output(case_id)
            rows.append({"case_id": case_id,
                         "primary_issue": output["assessment"]["primary_issue"],
                         "confidence": output["assessment"]["confidence"],
                         "refund_brl": output["financial_resolution"]["recommended_refund_brl"]})
        return rows

    @server.tool(description="Cases flagged by a human reviewer (from review/flags.jsonl).")
    def list_flagged() -> list[dict[str, Any]]:
        return store.flags()

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8002)
    parser.add_argument("--allow-origin", action="append", default=[],
                        help="browser host origin allowed by CORS, e.g. http://localhost:8080")
    args = parser.parse_args()
    import uvicorn
    from starlette.middleware.cors import CORSMiddleware

    server = build_server(Path(args.root))
    app = server.streamable_http_app(stateless_http=True, json_response=True)
    if args.allow_origin:  # browser-based hosts (ext-apps basic-host) call /mcp cross-origin
        app = CORSMiddleware(app, allow_origins=args.allow_origin, allow_methods=["*"],
                             allow_headers=["*"], expose_headers=["mcp-session-id"])
    print(f"case-review MCP server: http://{args.host}:{args.port}/mcp", file=sys.stderr)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
