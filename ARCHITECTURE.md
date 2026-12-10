# Architecture Record · Day 24 · Track 3

Thiết kế của `src/student_agent/workflow.py` (Phan Sỹ Hùng, 2A202603420). Tài liệu mô tả quyết định
kiểm chứng được qua code và trace; không ghi prompt hay chain-of-thought.

## 1. System overview

```text
inputs/<case_id>.json
   │  (CLI ghi case_received)
   ▼
Coordinator ── routing: order_status trước, rồi intent từ lời khách (regex, không LLM)
   │ task_assigned
   ├─► order-agent    get_order, get_order_items ─┐
   │     ├─ found=false ───────────────► insufficient_evidence
   │     ├─ canceled / unavailable ────► refund-agent (get_refunds)
   │     │        ├─ có refund ─► refund_pending / refund_failed
   │     │        └─ không ─────► payment-agent (get_payments) ─► canceled_/unavailable_order_paid
   │     ├─ intent "delivery" ─────────► shipment-agent (get_shipment)
   │     │        └─ late? ai trễ? xung đột nguồn? ─► late_delivery_* / unsupported_claim
   │     └─ intent "payment" ──────────► payment-agent (get_payments)
   │              └─ trùng auth? tổng > hàng+ship? nhiều phần? ─► duplicate / mismatch / split
   ├─► policy-agent   get_policy(topic) cho luật áp dụng (+ data_sources khi xung đột)
   │ handoff (decision_code + evidence_refs)
   ▼
Verifier (không gọi tool) ── PASS hoặc hạ cấp ─► verification_completed
   ▼
outputs/<case_id>.json  (CLI ghi case_finalized)

Mọi lời gọi MCP: agent ─► CaseRun.fetch ─► ResilientGateway.try_call ─► MCP server (audit)
```

Intent chỉ dùng để chọn agent; mọi số tiền, ngày và trạng thái đều lấy từ evidence. Đơn
`delivered` mà lời khách không rõ loại: payment-agent kiểm trước, nếu thanh toán ổn thì chuyển
shipment-agent.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | input case (`case_id`, `referenced_order_ids`, `customer_message`, `received_at`) | Chọn agent theo `order_status` và intent; ghép `Finding`; giao verifier. **Không gọi tool** | `task_assigned` cho từng agent; `handoff → verifier` với `DRAFT_<ISSUE>` |
| Order/item | `order_id` | `get_order`, `get_order_items`. Phát hiện đơn không tồn tại (`found=false`), trả trạng thái và item | `ORDER_FOUND` / `ORDER_NOT_FOUND` + ref |
| Payment | `order_id`, items | `get_payments`. Nhóm capture theo `(authorization_id, amount)`, so tổng capture với Σ(price + freight) | `DUPLICATE_CAPTURE`, `OVERCHARGE`, `VALID_SPLIT_PAYMENT`, `PAYMENT_MATCHES_ORDER`, `CAPTURED` |
| Shipment | `order_id`, order, items | `get_shipment`. Trễ theo ngày lịch; seller trễ khi `handed_to_carrier_at` > `shipping_limit_date` muộn nhất (so cả giờ); phát hiện xung đột order ↔ shipment | `LATE_SELLER_HANDOFF`, `LATE_CARRIER_TRANSIT`, `DELIVERED_ON_TIME`, `NOT_DELIVERED` |
| Refund | `order_id` | `get_refunds`. Trạng thái `pending`/`failed`, so `received_at` với `expected_by` | `REFUND_EXISTS` / `NO_REFUND_ISSUED` |
| Policy | topic | `get_policy(topic)`: `refund`, `late_delivery`, `refund_sla`, `payments`, `data_sources`. Đọc `refund_line_entity`, luật nguồn tin cậy | `POLICY_<TOPIC>`; `policy_decided` với `RULE_<ISSUE>` |
| Verifier | `Finding` + tập ref đã nhận trong case | Kiểm invariant (mục 6). **Không gọi tool** | `verification_completed` `PASS` hoặc `DOWNGRADED_<lý do>` |

Quyền gọi tool được ép trong code: `AGENT_TOOLS` là bảng trắng; `CaseRun.fetch` raise
`PermissionError` nếu một agent gọi tool ngoài phạm vi của mình.

## 3. Giao tiếp giữa các agent

- **Envelope**: specialist nhận từ coordinator `(case_id, order_id, evidence đã có)`; trả về
  một `decision_code` (trace `handoff`) cùng `evidence_refs` mà nó đã dùng, và dữ liệu có cấu
  trúc trong `Finding` (issue, status, confidence, causes, parties, refund_lines, actions, cited
  refs, entities, conflicts).
- **Correlation**: một `CaseRun` cho mỗi case; mọi `trace.emit` và mọi `gateway.try_call` dùng
  `case_id` của case đó. `ResilientGateway.forget_case` (CLI) xoá cache sau mỗi case.
- **Điều kiện handoff**: order-agent luôn bàn giao trước; refund-agent chạy khi đơn
  `canceled`/`unavailable`; payment-agent chạy khi không có refund hoặc intent là thanh toán;
  shipment-agent chạy khi intent là giao hàng; policy-agent chạy sau khi specialist đã xác định
  loại luật cần áp.
- **Timeout và vòng lặp**: không có vòng lặp. Luồng là cây quyết định có độ sâu tối đa 4 agent,
  mỗi tool được gọi tối đa 1 lần mỗi case (≤ 6 lời gọi logic). Timeout 60 s mỗi lời gọi do
  `RetryPolicy.call_timeout` lo.
- Trace chỉ chứa sự kiện và `decision_code` quan sát được, không chứa dữ liệu cá nhân hay suy luận.

## 4. Evidence lifecycle

1. `EvidenceGateway` kiểm schema `day24-mcp-evidence-v1` cho mọi response (`ContractError` → 
   `invalid_response`).
2. `CaseRun.fetch` nhận evidence qua `try_call`, thêm `evidence_ref` vào `run.received` (tập ref
   của **case này**) và emit `tool_result_consumed` (actor = agent, `tool_name`, ref).
3. Mỗi nhánh chỉ đưa vào `Finding.cited` các ref thực sự chứng minh kết luận (ví dụ
   `duplicate_charge`: order + payments + policy `payments`; không trích items). `found=false`
   và `items: []` vẫn được trích làm bằng chứng của sự vắng mặt.
4. Verifier kiểm `cited ⊆ received`; output `evidence_refs` = `cited`, nên mọi ref trong output
   đều có `tool_result_consumed` tương ứng.
5. Không có biến toàn cục giữ evidence; `CaseRun` bị bỏ sau mỗi case, nên ref không thể dùng chéo
   case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`). Server tiêm lỗi `"503 service unavailable, try again"`, khớp marker `503` / `try again` có sẵn trong `TRANSIENT_MARKERS` nên không cần sửa | Agent dùng `try_call`: hết retry thì `SourceUnavailable`, case thành `insufficient_evidence` / `needs_investigation`, confidence 0.2, chỉ trích ref đã nhận | `handoff` `TOOL_FAILED_TRANSIENT`, cause `SOURCE_UNAVAILABLE_<TOOL>`, `verification_completed` `PASS` |
| Not found | Không: cache âm theo idempotency key | `found=false` là evidence: `insufficient_evidence`, confidence 0.4, trích ref `get_order` | `handoff` `ORDER_NOT_FOUND` |
| Response sai evidence contract | Không | Như hàng 1 (`TOOL_FAILED_INVALID_RESPONSE`), không dùng dữ liệu đó | `TOOL_FAILED_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Không dùng LLM (rules only, `LLM_PROVIDER` trống) | Không áp dụng | Không áp dụng |
| Source conflict | Không (dữ liệu, không phải lỗi mạng) | Gọi `get_policy("data_sources")`; luật nói carrier tracking (shipment) là nguồn tin cậy → dùng shipment, ghi `data_conflicts`, confidence 0.85. Nếu luật không chỉ ra nguồn → `insufficient_evidence` | `data_conflicts[].resolution_code = CARRIER_TRACKING_AUTHORITATIVE`; `policy_decided` có ref `data_sources` |
| Invalid specialist result | Không | Verifier hạ cấp thành `insufficient_evidence` / `needs_investigation`, confidence 0.2, refund 0, giữ ref thật | `verification_completed` `DOWNGRADED_<REASON>` |

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`). Số đo thực tế (ví dụ
`fault=0.2`: 108 retry, 3 request thất bại hẳn, 3 case bị hạ cấp, 0 fallback của CLI) nằm trong
`results/runs.csv` và báo cáo.

## 6. Verification invariants

Verifier (`_verify`) kiểm trước khi chốt; một invariant hỏng là hạ cấp, không "sửa":

1. **Evidence ownership**: mọi ref trích dẫn nằm trong `run.received` (do server cấp trong case này).
2. **Claim linkage**: kết luận khác `insufficient_evidence` phải có ít nhất 1 ref.
3. **Money totals**: `recommended_refund_brl` = Σ `refund_lines.amount_brl` (làm tròn 2 số, tính
   trong `_output` từ chính các dòng); không có dòng âm.
4. **Status/refund/action**: `no_action` ⇒ refund 0; `action_required` ⇒ có hành động.
5. **Confidence bounds**: trong [0, 1]; `insufficient_evidence` ⇒ refund 0 và confidence ≤ 0.5.
6. **Entity scope**: `order_ids` ⊆ `referenced_order_ids` của case.
7. **Responsibility consistency**: party `seller` luôn mang `seller_id` lấy từ items; đơn
   `unavailable` không có item thì không đoán seller (`seller_ids` rỗng, party `platform`).
8. **Schema**: CLI validate `l3a-output-v2` sau khi `solve_case` trả về.

## 7. Reproducibility

- Python 3.12.10, venv `.venv`, `pip install -e ".[dev]"` (khoảng phiên bản ghim trong
  `pyproject.toml`: `mcp>=2,<3`, `httpx2>=2,<3`, `jsonschema>=4.25,<5`).
- Không LLM, không random trong workflow: cùng evidence cho cùng output (chỉ `evidence_ref` mới).
- Concurrency: CLI chạy tuần tự 100 case; trong một case các lời gọi cũng tuần tự (≤ 6).
- `RetryPolicy` mặc định (3 lần, base 0.5 s, max 8 s, jitter 0.25, timeout 60 s).
- Lệnh: `day24 mock-server` → `day24 run --note "final"` → `day24 validate` → `day24 package` →
  `day24 verify --mssv 2A202603420`. Trên máy bị Application Control chặn `.exe`, chạy
  `python -m student_agent.cli <lệnh>`.
- Một lần chạy 100 case ở `fault=0`: 398 request MCP, vài giây với server local.
